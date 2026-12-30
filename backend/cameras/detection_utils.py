"""Persist ML detection readings with light deduplication."""

from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.utils import timezone

from .clip_capture import schedule_detection_clip
from .models import Camera, CameraPurpose, ClipStatus, DetectionEvent

logger = logging.getLogger(__name__)

DEFAULT_MIN_CONFIDENCE = 0.45
_GENERIC_EMPLOYEE_LABELS = frozenset({"unknown", "person", "face", ""})
# The CCTV AI only reports people (tracking + faces) and mobile phones. Every other class
# (vehicles, weapons, fire / smoke, custom objects, plates) was removed; dets of other
# classes or from other models are dropped here as a safety net.
_PERSON_CLASS_NAMES = frozenset({"person", "face"})
_PHONE_CLASS_NAMES = frozenset({"cell phone", "cell_phone", "mobile phone", "phone"})
# Alert raised when the ML node's phone detector (ScreenGuard YOLO11x ONNX + mouse veto) reports
# a mobile phone on a phone_detection camera. Older events may still carry "phone_use".
PHONE_ALERT_CLASS_NAME = "phone_detected"
# Specialist models that no longer exist; anything still tagged with them is ignored.
_REMOVED_MODEL_TAGS = frozenset({"custom", "smoke", "weapon", "plate"})

# Crowd alert state: camera_id → currently in a crowd episode (above threshold).
_crowd_active: dict[int, bool] = {}
_crowd_lock = threading.Lock()

# Episode alerts (phone detected): (camera_id, alert_key) → active.
_alert_active: dict[tuple[int, str], bool] = {}
_alert_last_seen: dict[tuple[int, str], float] = {}
_alert_lock = threading.Lock()


def _model_tag(det: dict[str, Any]) -> str:
    return str(det.get("model_tag") or det.get("model") or "").strip().lower()


def _det_class(det: dict[str, Any]) -> str:
    return str(det.get("class_name") or det.get("label") or "").strip().lower()


def is_phone_detection(det: dict[str, Any]) -> bool:
    """A mobile-phone box from the ML node's phone detector (class_name "cell phone")."""
    if _model_tag(det) in _REMOVED_MODEL_TAGS:
        return False
    return str(det.get("class_name") or "").strip().lower() in _PHONE_CLASS_NAMES


def filter_detections_for_camera(camera: Camera, detections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only detections for the AI purposes selected on this camera.

    face_recognition / attendance → person + face boxes.
    phone_detection               → mobile-phone boxes (+ person boxes).
    """
    purposes = set(camera.purpose_list())
    want_people = bool(
        purposes & {CameraPurpose.FACE_RECOGNITION, CameraPurpose.ATTENDANCE, CameraPurpose.PHONE_DETECTION}
    )
    want_phones = CameraPurpose.PHONE_DETECTION in purposes
    kept: list[dict[str, Any]] = []
    for det in detections or []:
        if not isinstance(det, dict):
            continue
        if _model_tag(det) in _REMOVED_MODEL_TAGS:
            continue
        if want_people and _det_class(det) in _PERSON_CLASS_NAMES:
            kept.append(det)
        elif want_phones and is_phone_detection(det):
            kept.append(det)
    return kept


def resolve_employee_name(label: str, class_name: str) -> str:
    """Map ML face-recognition label to employee_name for person/face detections."""
    employee_name, _ = resolve_staff_identity(label, class_name)
    return employee_name


def resolve_staff_identity(label: str, class_name: str) -> tuple[str, str]:
    """Return (employee_name, personal_number) for recognized person/face detections."""
    lbl = (label or "").strip()
    cls = (class_name or "").strip().lower()
    if cls not in ("person", "face") or lbl.lower() in _GENERIC_EMPLOYEE_LABELS:
        return "", ""

    from ml.face_sync import resolve_staff_for_face_label

    staff = resolve_staff_for_face_label(lbl)

    if staff is None:
        return lbl[:150], ""

    employee_name = (staff.full_name or lbl).strip()[:150]
    personal_number = (staff.personal_number or "").strip()[:50]
    return employee_name, personal_number


def _dedup_seconds() -> int:
    raw = getattr(settings, "DETECTION_DEDUP_SECONDS", 5)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 5


def _track_dedup_seconds() -> int:
    """ByteTrack ids restart with the ML process, so a track id only dedupes recent rows."""
    try:
        return max(30, int(getattr(settings, "DETECTION_TRACK_DEDUP_SECONDS", 600)))
    except (TypeError, ValueError):
        return 600


def _crowd_threshold() -> int:
    try:
        return max(1, int(getattr(settings, "CROWD_ALERT_THRESHOLD", 10)))
    except (TypeError, ValueError):
        return 10


def _crowd_min_confidence() -> float:
    try:
        return float(getattr(settings, "CROWD_ALERT_MIN_CONFIDENCE", 0.25))
    except (TypeError, ValueError):
        return 0.25


def _alert_min_confidence() -> float:
    try:
        return float(getattr(settings, "ALERT_EPISODE_MIN_CONFIDENCE", 0.25))
    except (TypeError, ValueError):
        return 0.25


def count_persons(detections: list[dict[str, Any]], *, min_confidence: float | None = None) -> int:
    """Count YOLO person boxes (class_name=person). Faces are ignored to avoid double-counting."""
    conf_floor = _crowd_min_confidence() if min_confidence is None else float(min_confidence)
    total = 0
    for det in detections or []:
        cls = str(det.get("class_name") or "").strip().lower()
        if cls != "person":
            continue
        try:
            confidence = float(det.get("confidence", 0))
        except (TypeError, ValueError):
            continue
        if confidence < conf_floor:
            continue
        total += 1
    return total


def _box_iou(a: list[Any], b: list[Any]) -> float:
    try:
        a = [float(v) for v in a[:4]]
        b = [float(v) for v in b[:4]]
    except (TypeError, ValueError):
        return 0.0
    if len(a) < 4 or len(b) < 4:
        return 0.0
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def same_spot_alert_exists(camera: Camera, class_name: str, bbox: list[Any] | None) -> bool:
    """An alert of this kind was already raised on this camera at (about) this spot recently.

    Someone using a phone in the same place (e.g. at a desk) is alerted once, not again every
    time the detection flickers off and on between polls. Moved → a new alert.
    """
    hours = float(getattr(settings, "ALERT_SAME_SPOT_HOURS", 12) or 0)
    if hours <= 0 or not bbox or len(bbox) < 4:
        return False
    since = timezone.now() - timedelta(hours=hours)
    recent = DetectionEvent.objects.filter(
        camera=camera, is_alert=True, class_name=class_name, created_at__gte=since
    ).values_list("bbox", flat=True)[:50]
    return any(_box_iou(bbox, prev or []) >= 0.3 for prev in recent)


def _create_alert_detection_event(
    camera: Camera,
    *,
    class_name: str,
    label: str,
    confidence: float,
    bbox: list[Any] | None = None,
    track_event: str = "alert",
) -> DetectionEvent:
    clip_enabled = bool(getattr(settings, "DETECTION_CLIP_ENABLED", True))
    event = DetectionEvent.objects.create(
        camera=camera,
        class_name=class_name[:80],
        label=label[:120],
        employee_name="",
        personal_number="",
        confidence=float(confidence),
        bbox=bbox or [],
        is_alert=True,
        clip_status=ClipStatus.PENDING if clip_enabled else ClipStatus.SKIPPED,
        track_event=track_event[:16],
    )
    if clip_enabled:
        schedule_detection_clip(camera.pk, event.pk)
    try:
        from realtime.sio_app import emit_invalidate

        emit_invalidate(["cameras", "detections", "alerts"], throttle_sec=0.5)
    except Exception:
        logger.debug("Alert realtime emit failed", exc_info=True)
    return event


def maybe_emit_crowd_alert(camera: Camera, detections: list[dict[str, Any]]) -> int:
    """Create one Crowd DetectionEvent + realtime notify when person_count > threshold.

    State machine (per camera):
      > threshold and not active → SAVE + notify, mark active
      > threshold and active     → no-op (same crowd episode)
      ≤ threshold and active     → clear episode (no row)
      ≤ threshold and not active → no-op

    Next time count goes above threshold again → SAVE + notify again.
    """
    if not bool(getattr(settings, "CROWD_ALERT_ENABLED", True)):
        return 0

    threshold = _crowd_threshold()
    person_count = count_persons(detections)
    cam_id = int(camera.pk)
    should_create = False

    with _crowd_lock:
        active = bool(_crowd_active.get(cam_id, False))
        if person_count > threshold:
            if not active:
                _crowd_active[cam_id] = True
                should_create = True
        elif active:
            _crowd_active[cam_id] = False
            logger.info(
                "Crowd cleared camera=%s name=%s zone=%s people=%s threshold=%s",
                cam_id,
                camera.name,
                camera.zone or "",
                person_count,
                threshold,
            )

    if not should_create:
        return 0

    zone = (camera.zone or "").strip() or "—"
    cam_name = (camera.name or camera.code or f"cam-{cam_id}").strip()
    label = f"Crowd Detected: {person_count} people @ {cam_name} / {zone}"[:120]

    event = _create_alert_detection_event(
        camera,
        class_name="crowd",
        label=label,
        confidence=1.0,
        bbox=[],
        track_event="crowd",
    )

    logger.warning(
        "Crowd alert saved event=%s camera=%s zone=%s people=%s threshold=%s",
        event.pk,
        cam_name,
        zone,
        person_count,
        threshold,
    )
    return 1


def _phone_alert_min_confidence() -> float:
    try:
        return float(getattr(settings, "PHONE_ALERT_MIN_CONFIDENCE", 0.30))
    except (TypeError, ValueError):
        return 0.30


_PHONE_PERSON_MIN_CONFIDENCE = 0.25


def _person_boxes(detections: list[dict[str, Any]]) -> list[list[float]]:
    boxes = []
    for det in detections or []:
        if not isinstance(det, dict) or str(det.get("class_name") or "").strip().lower() != "person":
            continue
        try:
            if float(det.get("confidence") or 0.0) < _PHONE_PERSON_MIN_CONFIDENCE:
                continue
            x1, y1, x2, y2 = [float(v) for v in (det.get("bbox") or [])[:4]]
        except (TypeError, ValueError):
            continue
        if x2 > x1 and y2 > y1:
            boxes.append([x1, y1, x2, y2])
    return boxes


def phone_is_with_a_person(phone: dict[str, Any], people: list[list[float]]) -> bool:
    """The phone's centre lies inside a person box grown by PHONE_ALERT_PERSON_MARGIN."""
    try:
        x1, y1, x2, y2 = [float(v) for v in (phone.get("bbox") or [])[:4]]
    except (TypeError, ValueError):
        return False
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    try:
        margin = max(0.0, float(getattr(settings, "PHONE_ALERT_PERSON_MARGIN", 0.25)))
    except (TypeError, ValueError):
        margin = 0.25
    for px1, py1, px2, py2 in people:
        mx, my = (px2 - px1) * margin, (py2 - py1) * margin
        if px1 - mx <= cx <= px2 + mx and py1 - my <= cy <= py2 + my:
            return True
    return False


def _phone_conf(det: dict[str, Any]) -> float:
    try:
        return float(det.get("confidence") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def maybe_emit_phone_alerts(camera: Camera, detections: list[dict[str, Any]]) -> int:
    """One "phone_detected" alert per episode when a mobile phone is seen on camera.

    Only on cameras with the phone_detection purpose, only at PHONE_ALERT_MIN_CONFIDENCE or more,
    and only when a person is holding the phone or is right next to it (PHONE_ALERT_REQUIRE_PERSON). The ML node already confirms a phone over
    consecutive frames (ScreenGuard streak) and drops desk mice. Same episode technique as crowd
    (save + notify once while it lasts, re-arm once it clears) and the same-spot rule
    (ALERT_SAME_SPOT_HOURS), so a phone lying on a desk is not re-alerted every poll.
    """
    if not bool(getattr(settings, "ALERT_EPISODE_ENABLED", True)):
        return 0
    if not camera.has_purpose(CameraPurpose.PHONE_DETECTION):
        return 0

    key = PHONE_ALERT_CLASS_NAME
    conf_floor = _phone_alert_min_confidence()
    cam_id = int(camera.pk)
    state_key = (cam_id, key)

    # Best phone this frame (fresh hits before stale re-published boxes).
    need_person = bool(getattr(settings, "PHONE_ALERT_REQUIRE_PERSON", True))
    people = _person_boxes(detections) if need_person else []
    best: dict[str, Any] | None = None
    count = 0
    for det in detections or []:
        if not isinstance(det, dict) or not is_phone_detection(det):
            continue
        confidence = _phone_conf(det)
        if confidence < conf_floor:
            continue
        if need_person and not phone_is_with_a_person(det, people):
            continue
        if not det.get("stale"):
            count += 1
        if (
            best is None
            or (best.get("stale") and not det.get("stale"))
            or (bool(best.get("stale")) == bool(det.get("stale")) and confidence >= _phone_conf(best))
        ):
            best = det

    zone = (camera.zone or "").strip() or "—"
    cam_name = (camera.name or camera.code or f"cam-{cam_id}").strip()

    if best is None:
        rearm = float(getattr(settings, "PHONE_ALERT_REARM_SEC", 60) or 0)
        with _alert_lock:
            if time.monotonic() - _alert_last_seen.get(state_key, float("-inf")) < rearm:
                return 0
            was_active = _alert_active.pop(state_key, False)
        if was_active:
            logger.info("Alert cleared key=%s camera=%s name=%s zone=%s", key, cam_id, cam_name, zone)
        return 0

    with _alert_lock:
        _alert_last_seen[state_key] = time.monotonic()
        # A stale box may keep an episode alive but never opens a new one.
        if _alert_active.get(state_key, False) or best.get("stale"):
            return 0
        _alert_active[state_key] = True

    bbox = best.get("bbox") or []
    if same_spot_alert_exists(camera, key, bbox):
        return 0

    confidence = _phone_conf(best)
    many = f" ({count} phones)" if count > 1 else ""
    label = f"Mobile phone detected{many} @ {cam_name} / {zone}"[:120]
    event = _create_alert_detection_event(
        camera,
        class_name=key,
        label=label,
        confidence=confidence,
        bbox=bbox,
        track_event="alert",
    )
    logger.warning(
        "Alert saved key=%s event=%s camera=%s zone=%s conf=%.3f",
        key,
        event.pk,
        cam_name,
        zone,
        confidence,
    )
    return 1


def evaluate_camera_alerts(camera: Camera, detections: list[dict[str, Any]]) -> int:
    """Run all episode-based alerts (crowd + phone detected). Additive only."""
    total = 0
    try:
        total += maybe_emit_crowd_alert(camera, detections)
    except Exception:
        logger.exception("Crowd alert evaluation failed for camera %s", camera.pk)
    try:
        total += maybe_emit_phone_alerts(camera, detections)
    except Exception:
        logger.exception("Phone alert evaluation failed for camera %s", camera.pk)
    return total


def save_manual_detections(
    camera: Camera,
    detections: list[dict[str, Any]],
    *,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
) -> list[DetectionEvent]:
    """Persist a one-off "Detect now" frame with the live-poll floors and dedupe rules.

    Same confidence floor and short same-label window as save_detection_batch, and the
    same-spot rule for alerts, but without touching object-tracking visit state (a single
    manual frame must not count as a missed poll for tracked objects).
    """
    clip_enabled = bool(getattr(settings, "DETECTION_CLIP_ENABLED", True))
    window = _dedup_seconds()
    since = timezone.now() - timedelta(seconds=max(1, window)) if window > 0 else None
    saved: list[DetectionEvent] = []
    seen: set[tuple[str, str]] = set()
    for det in filter_detections_for_camera(camera, detections or []):
        label = str(det.get("label") or det.get("class_name") or "").strip()
        class_name = str(det.get("class_name") or label or "object").strip()
        if not label:
            continue
        try:
            confidence = float(det.get("confidence", 0))
        except (TypeError, ValueError):
            continue
        if confidence < min_confidence:
            continue
        key = (label.lower(), class_name.lower())
        if key in seen:
            continue
        seen.add(key)
        if since is not None and DetectionEvent.objects.filter(
            camera=camera, label=label[:120], class_name=class_name[:80], created_at__gte=since
        ).exists():
            continue
        is_alert = bool(det.get("alert"))
        if is_alert and same_spot_alert_exists(camera, class_name[:80], det.get("bbox") or []):
            continue
        employee_name, personal_number = resolve_staff_identity(label, class_name)
        event = DetectionEvent.objects.create(
            camera=camera,
            class_name=class_name[:80],
            label=label[:120],
            employee_name=employee_name,
            personal_number=personal_number,
            confidence=confidence,
            bbox=det.get("bbox") or [],
            is_alert=is_alert,
            clip_status=ClipStatus.PENDING if clip_enabled else ClipStatus.SKIPPED,
        )
        schedule_detection_clip(camera.pk, event.pk)
        saved.append(event)
    return saved


def save_detection_batch(
    camera: Camera,
    detections: list[dict[str, Any]],
    *,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    dedup_seconds: int | None = None,
) -> int:
    """Save detections from a live ML poll. Returns number of new rows created.

    Uses ByteTrack local track id + ReID global object id so the same object is
    captured once.
    Call it for empty polls too — they count as misses toward an object's exit.
    """
    detections = filter_detections_for_camera(camera, detections or [])

    alert_saved = evaluate_camera_alerts(camera, detections)

    from object_tracking.services import (
        finalize_stale_visits_globally,
        is_excluded_detection,
        mark_detection_captured,
        record_camera_poll,
        upsert_global_object,
    )

    dedup_window = _dedup_seconds() if dedup_seconds is None else max(0, dedup_seconds)
    now = timezone.now()
    since = now - timedelta(seconds=max(1, dedup_window)) if dedup_window > 0 else None
    track_since = now - timedelta(seconds=_track_dedup_seconds())
    saved = alert_saved
    active_track_ids: set[int] = set()
    seen_visit_ids: set[int] = set()

    for det in detections:
        if is_excluded_detection(det):
            continue

        label = str(det.get("label") or det.get("class_name") or "").strip()
        class_name = str(det.get("class_name") or label or "object").strip()
        if not label:
            continue
        try:
            confidence = float(det.get("confidence", 0))
        except (TypeError, ValueError):
            continue
        if confidence < min_confidence:
            continue

        track_id = det.get("track_id")
        try:
            track_id_i = int(track_id) if track_id is not None else None
        except (TypeError, ValueError):
            track_id_i = None
        if track_id_i is not None:
            active_track_ids.add(track_id_i)

        clip_enabled = bool(getattr(settings, "DETECTION_CLIP_ENABLED", True))
        employee_name, personal_number = resolve_staff_identity(label, class_name)

        # Attendance is marked only by the InsightFace CCTV worker (recognition), not by
        # detection labels, so the old no-op attendance hook was removed here.

        global_obj = None
        visit = None
        should_capture = False
        try:
            global_obj, visit, should_capture = upsert_global_object(
                camera, det, claimed_visit_ids=seen_visit_ids
            )
        except Exception:
            logger.exception("Global object upsert failed for camera %s", camera.pk)
            should_capture = False
        if visit is not None:
            seen_visit_ids.add(visit.pk)

        if not should_capture:
            continue

        # Fallback short-window dedupe when tracker/ReID did not assign an identity yet
        if global_obj is None and since is not None and DetectionEvent.objects.filter(
            camera=camera,
            label=label,
            class_name=class_name,
            created_at__gte=since,
        ).exists():
            continue

        if track_id_i is not None and visit is None and DetectionEvent.objects.filter(
            camera=camera,
            local_track_id=track_id_i,
            class_name=class_name[:80],
            created_at__gte=track_since,
        ).exists():
            continue

        global_code = (global_obj.code if global_obj is not None else str(det.get("global_object_id") or ""))[:32]

        try:
            infer_w = int(det.get("frame_width") or 0) or None
        except (TypeError, ValueError):
            infer_w = None
        try:
            infer_h = int(det.get("frame_height") or 0) or None
        except (TypeError, ValueError):
            infer_h = None

        event = DetectionEvent.objects.create(
            camera=camera,
            class_name=class_name[:80],
            label=label[:120],
            employee_name=employee_name,
            personal_number=personal_number,
            confidence=confidence,
            bbox=det.get("bbox") or [],
            infer_frame_width=infer_w,
            infer_frame_height=infer_h,
            is_alert=bool(det.get("alert")),
            clip_status=ClipStatus.PENDING if clip_enabled else ClipStatus.SKIPPED,
            local_track_id=track_id_i,
            person_qr=global_code,
            track_event="enter",
        )
        if global_obj is not None:
            try:
                mark_detection_captured(global_obj, event.pk, visit=visit)
            except Exception:
                logger.exception("Failed to mark global object %s captured", global_obj.code)
        schedule_detection_clip(camera.pk, event.pk)
        saved += 1

    try:
        record_camera_poll(camera, seen_visit_ids=seen_visit_ids, active_track_ids=active_track_ids)
        finalize_stale_visits_globally(limit=50)
    except Exception:
        logger.exception("Failed to finalize exited object tracks for camera %s", camera.pk)

    return saved
