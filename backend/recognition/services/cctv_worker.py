"""CCTV attendance from the ML node's live face tracks.

The backend runs no face model and opens no camera stream for attendance. The camera's ML node
already decodes it once (native resolution for ``attendance`` cameras), detects people, tracks them
(ByteTrack) and recognises each face with the single GPU face engine against the staff gallery the
backend pushed (``ml.face_sync.push_face_embeddings_to_ml``). This worker polls those live
detections and applies the attendance policy:

  * a track must name the same staff member in CONFIRM_CCTV polls (clear majority of its votes),
  * one punch per staff member per camera per cooldown,
  * liveness of the proof frame is checked on the ML node before punching,
  * unknown / borderline tracks go to the review queue with their crop and embedding.

Status / events keep the same shape the Attendance Monitor (CctvOverview) reads.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

import cv2
import numpy as np
from django.conf import settings
from django.db import close_old_connections

from config.db import release_db
from recognition.services.snapshot_saver import save_detection_snapshot, snapshot_to_dict

logger = logging.getLogger(__name__)

VOTE_WINDOW = 6
MIN_VOTE_AGREEMENT = 0.6
# A track not seen for this long is finished (its ByteTrack id may be reused).
TRACK_STALE_SECONDS = 30.0
CAMERA_REFRESH_SECONDS = 300.0
PREVIEW_EVERY_N_POLLS = 4
GALLERY_REFRESH_SECONDS = 60.0
# Below this ML match score an unknown track is "unknown"; between it and the threshold it is
# held for review (HR can say who it was, which also teaches the gallery).
SOFT_MISS_SCORE = 0.28

_URL_CREDS_RE = re.compile(r"(?i)(rtsp|https?)://[^/@\s]*@")
_RTSP_PARAM_RE = re.compile(r"(?i)(rtsp_url=)[^&\s'\"]+")
_SECRET_PARAM_RE = re.compile(r"(?i)([?&](?:key|token)=)[^&\s'\"]+")


def redact(text) -> str:
    """Strip camera credentials (user:pass@, ?rtsp_url=, ?key=) from errors shown in the UI or logs."""
    out = _URL_CREDS_RE.sub(lambda m: f"{m.group(1)}://***@", str(text or ""))
    out = _RTSP_PARAM_RE.sub(r"\1***", out)
    return _SECRET_PARAM_RE.sub(r"\1***", out)


def _scan_interval() -> float:
    return max(0.2, float(getattr(settings, "ATTENDANCE_CCTV_SCAN_INTERVAL", 0.5)))


def _match_cooldown() -> int:
    return max(30, int(getattr(settings, "ATTENDANCE_CAMERA_MARK_COOLDOWN_SECONDS", 120)))


def _cctv_threshold() -> float:
    return float(getattr(settings, "ATTENDANCE_CCTV_SIMILARITY_THRESHOLD", 0.50))


def _proof_width() -> int:
    return max(640, min(4096, int(getattr(settings, "ATTENDANCE_VIDEO_WIDTH", 3840) or 3840)))


def _decode_jpeg_bgr(jpeg: bytes):
    if not jpeg:
        return None
    return cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)


def _load_camera(camera_id: int):
    from cameras.models import Camera

    close_old_connections()
    try:
        return Camera.objects.filter(pk=camera_id).select_related("nvr", "ml_server").first()
    finally:
        release_db()


def _fetch_camera_jpeg(camera, *, evidence: bool) -> tuple[np.ndarray | None, str]:
    """One frame from the camera's ML node: the frame the detections came from (evidence) or the
    full main-stream attendance frame. Never opens a second stream."""
    import requests
    from urllib.parse import urlencode

    from ml.client import MLServiceError, ml_auth_headers, ml_live_jpeg_evidence_url_for_camera, require_camera_ml_url

    if camera is None:
        return None, "Camera not found"
    urls: list[str] = []
    try:
        if evidence:
            urls.append(ml_live_jpeg_evidence_url_for_camera(camera))
        base = require_camera_ml_url(camera)
        key = (camera.stream_key or f"cam-{camera.pk}").strip()
        urls.append(f"{base}/live/cam/{key}/jpeg/attendance?{urlencode({'width': str(_proof_width())})}")
    except (MLServiceError, Exception) as exc:
        return None, redact(exc)
    last_err = "No ML JPEG URL"
    for url in urls:
        if not url:
            continue
        try:
            resp = requests.get(url, timeout=(2.0, 5.0), headers=ml_auth_headers())
        except requests.RequestException as exc:
            last_err = redact(exc)
            continue
        if resp.status_code != 200 or not resp.content:
            last_err = f"HTTP {resp.status_code}"
            continue
        frame = _decode_jpeg_bgr(resp.content)
        if frame is not None:
            return frame, ""
        last_err = "JPEG decode failed"
    return None, last_err


def _emit_attendance_realtime(*, throttle_sec: float = 1.5) -> None:
    """Push monitor/dashboard refresh when in-memory CCTV runtime changes."""
    try:
        from realtime.sio_app import emit_invalidate

        emit_invalidate(["attendance", "recognition", "hr"], throttle_sec=throttle_sec)
    except Exception:
        logger.debug("[cctv] realtime emit skipped", exc_info=True)


def _is_face_detection(det: dict) -> bool:
    name = str(det.get("class_name") or "").strip().lower()
    try:
        class_id = int(det.get("class_id", -1))
    except (TypeError, ValueError):
        class_id = -1
    return class_id in (0, 80) or name in ("person", "face")


def _scaled_bbox(bbox, frame_wh: tuple[int, int], target_shape) -> list[float] | None:
    """Detection box (in the ML node's inference frame) → pixels of ``target_shape``."""
    if not bbox or len(bbox) < 4:
        return None
    src_w, src_h = frame_wh
    tgt_h, tgt_w = target_shape[:2]
    sx = tgt_w / float(src_w) if src_w else 1.0
    sy = tgt_h / float(src_h) if src_h else 1.0
    x1, y1, x2, y2 = [float(v) for v in bbox[:4]]
    return [x1 * sx, y1 * sy, x2 * sx, y2 * sy]


@dataclass
class TrackVotes:
    """Votes of one ML ByteTrack id on one camera."""

    track_id: int
    votes: deque = field(default_factory=lambda: deque(maxlen=VOTE_WINDOW))
    last_seen: float = 0.0
    hits: int = 0
    attendance_written: bool = False
    review_queued: bool = False
    best: tuple | None = None  # (score, bbox, embedding)
    face_bbox: list | None = None

    def tally(self) -> tuple[int | None, int, bool, float]:
        """(leading staff id, its votes, clear majority of identified votes, its best score)."""
        identified = [(sid, score) for sid, score in self.votes if sid]
        if not identified:
            return None, 0, False, 0.0
        counts: dict[int, int] = {}
        for sid, _score in identified:
            counts[sid] = counts.get(sid, 0) + 1
        leader = max(counts, key=counts.get)
        agree = counts[leader]
        best_score = max(score for sid, score in identified if sid == leader)
        return leader, agree, agree / len(identified) >= MIN_VOTE_AGREEMENT, best_score


@dataclass
class CameraRuntimeState:
    camera_id: int
    name: str
    running: bool = False
    connected: bool = False
    last_error: str = ""
    last_frame_at: str | None = None
    frames_processed: int = 0
    gallery_size: int = 0
    last_events: deque = field(default_factory=lambda: deque(maxlen=30))
    last_jpeg: bytes | None = None
    thread: threading.Thread | None = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    match_cooldown: dict = field(default_factory=dict)
    tracks: dict = field(default_factory=dict)


class CCTVWorkerManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._cameras: dict[int, CameraRuntimeState] = {}
        self._scan_interval = _scan_interval()
        self._label_cache: dict[str, tuple[float, int | None]] = {}

    # ---- status (shape read by the Attendance Monitor) ----------------------------------------

    def list_status(self) -> list[dict]:
        with self._lock:
            return [self._status_dict(state) for state in self._cameras.values()]

    def get_status(self, camera_id: int) -> dict | None:
        with self._lock:
            state = self._cameras.get(camera_id)
            return self._status_dict(state) if state else None

    def get_snapshot_jpeg(self, camera_id: int) -> bytes | None:
        with self._lock:
            state = self._cameras.get(camera_id)
            return state.last_jpeg if state else None

    def get_events(self, camera_id: int | None = None, limit: int = 40) -> list[dict]:
        with self._lock:
            if camera_id is not None:
                state = self._cameras.get(camera_id)
                return list(state.last_events)[:limit] if state else []
            events = []
            for state in self._cameras.values():
                events.extend(state.last_events)
            events.sort(key=lambda e: e.get("time", ""), reverse=True)
            return events[:limit]

    # ---- start / stop ---------------------------------------------------------------------------

    def start_camera(
        self,
        camera_id: int,
        name: str,
        rtsp_url: str = "",
        start_delay: float = 0.0,
        stream_key: str = "",
    ) -> dict:
        """``rtsp_url`` is accepted for compatibility and ignored: the ML node owns the stream."""
        del rtsp_url
        with self._lock:
            existing = self._cameras.get(camera_id)
            if existing and existing.running:
                return self._status_dict(existing)
            if existing and existing.thread is not None and existing.thread.is_alive():
                existing.last_error = "Previous worker is still stopping - try again in a few seconds"
                return self._status_dict(existing)
            state = CameraRuntimeState(camera_id=camera_id, name=name, stop_event=threading.Event())
            thread = threading.Thread(
                target=self._run_camera,
                args=(state, start_delay),
                name=f"cctv-attendance-{camera_id}",
                daemon=True,
            )
            state.thread = thread
            state.running = True
            self._cameras[camera_id] = state
            thread.start()
            return self._status_dict(state)

    def stop_camera(self, camera_id: int) -> dict | None:
        with self._lock:
            state = self._cameras.get(camera_id)
            if not state:
                return None
            state.stop_event.set()
            state.running = False
            thread = state.thread
        if thread and thread.is_alive():
            thread.join(timeout=5)
        with self._lock:
            state.connected = False
            return self._status_dict(state)

    def start_all(self, cameras: list[dict]) -> list[dict]:
        return [
            self.start_camera(
                c["id"],
                c["name"],
                c.get("rtsp_url", ""),
                start_delay=i * 0.5,
                stream_key=str(c.get("stream_key") or f"cam-{c['id']}"),
            )
            for i, c in enumerate(cameras)
        ]

    def stop_all(self) -> list[dict]:
        with self._lock:
            ids = list(self._cameras.keys())
        return [status for cid in ids if (status := self.stop_camera(cid))]

    def _status_dict(self, state: CameraRuntimeState) -> dict:
        return {
            "camera_id": state.camera_id,
            "name": state.name,
            "running": state.running,
            "connected": state.connected,
            "last_error": redact(state.last_error),
            "last_frame_at": state.last_frame_at,
            "frames_processed": state.frames_processed,
            "gallery_size": state.gallery_size,
            "recent_events": list(state.last_events)[:8],
            "has_snapshot": state.last_jpeg is not None,
        }

    # ---- policy ---------------------------------------------------------------------------------

    def _resolve_staff_id(self, label: str) -> int | None:
        """ML face label → local Staff id (cached 60 s; ambiguous / unknown labels → None)."""
        value = (label or "").strip()
        lowered = value.lower()
        if not value or lowered in ("unknown", "person", "face") or lowered.startswith("unknown:"):
            return None
        now = time.time()
        cached = self._label_cache.get(value)
        if cached and now - cached[0] < 60.0:
            return cached[1]
        from ml.face_sync import resolve_staff_for_face_label

        close_old_connections()
        try:
            staff = resolve_staff_for_face_label(value)
        finally:
            release_db()
        staff_id = staff.pk if staff is not None else None
        self._label_cache[value] = (now, staff_id)
        return staff_id

    def _event(self, state: CameraRuntimeState, track: TrackVotes, **extra) -> dict:
        return {
            "time": datetime.now().strftime("%H:%M:%S"),
            "camera_id": state.camera_id,
            "camera_name": state.name,
            "track_id": track.track_id,
            "hits": track.hits,
            **extra,
        }

    def process_detections(
        self,
        state: CameraRuntimeState,
        payload: dict,
        now: float,
        *,
        camera=None,
        camera_zone: str = "mixed",
        cooldown: int | None = None,
    ) -> None:
        """One poll of the camera's live detections: vote per track, punch confirmed staff."""
        from recognition.services.match_confirm import CONFIRM_CCTV

        cooldown = _match_cooldown() if cooldown is None else cooldown
        threshold = _cctv_threshold()
        frame_wh = (int(payload.get("frame_width") or 0), int(payload.get("frame_height") or 0))
        seen: set[int] = set()
        for det in payload.get("detections") or []:
            if not _is_face_detection(det) or det.get("track_id") is None:
                continue
            try:
                track_id = int(det["track_id"])
            except (TypeError, ValueError):
                continue
            seen.add(track_id)
            track = state.tracks.get(track_id)
            if track is None or now - track.last_seen > TRACK_STALE_SECONDS:
                track = TrackVotes(track_id=track_id)
                state.tracks[track_id] = track
            track.last_seen = now
            track.hits += 1

            embedding = det.get("face_embedding") or []
            score = float(det.get("face_match_score") or 0.0)
            label = str(det.get("label") or "")
            if not embedding:
                continue  # no usable face this poll (turned away, too small, blurry): no vote
            staff_id = self._resolve_staff_id(label) if score >= threshold else None
            track.votes.append((staff_id, score))
            if track.best is None or score > track.best[0]:
                track.best = (score, det.get("bbox"), embedding)
                if det.get("face_bbox"):
                    track.face_bbox = list(det.get("face_bbox"))

            leader, agree, majority, best_score = track.tally()
            if leader is None:
                self._handle_unidentified(state, track, score, label, frame_wh, camera, CONFIRM_CCTV)
                continue
            event = self._event(
                state,
                track,
                matched=True,
                staff_id=leader,
                gallery_key=f"staff-{leader}",
                confidence=round(best_score, 4),
                message=f"Track #{track_id} identified",
                votes=agree,
            )
            if agree < CONFIRM_CCTV or not majority:
                event["message"] = f"Tracking #{track_id} ({min(agree, CONFIRM_CCTV)}/{CONFIRM_CCTV})"
                event["attendance"] = {
                    "action": "pending",
                    "message": (
                        f"Confirming ({min(agree, CONFIRM_CCTV)}/{CONFIRM_CCTV})"
                        if majority
                        else "Frames disagree on identity — not marked"
                    ),
                    "status": "",
                }
                state.last_events.appendleft(event)
                continue
            if track.attendance_written:
                continue
            gallery_key = f"staff-{leader}"
            if now - state.match_cooldown.get(gallery_key, 0.0) < cooldown:
                event["message"] = f"Track #{track_id} (cooldown)"
                event["attendance"] = {"action": "ignored", "message": "Duplicate recognition within cooldown", "status": ""}
                track.attendance_written = True
                state.last_events.appendleft(event)
                continue
            self._punch(state, track, leader, best_score, event, frame_wh, camera, camera_zone, now)

        for tid in [t for t, tr in state.tracks.items() if t not in seen and now - tr.last_seen > TRACK_STALE_SECONDS]:
            state.tracks.pop(tid, None)

    def _handle_unidentified(self, state, track: TrackVotes, score: float, label: str, frame_wh, camera, needed: int) -> None:
        from recognition.models import FaceSample
        from recognition.services.reviews import enqueue_match_review, record_unknown

        if len(track.votes) < needed or track.review_queued:
            return
        track.review_queued = True
        best_score = track.best[0] if track.best else score
        if best_score >= SOFT_MISS_SCORE:
            enqueue_match_review(confidence=best_score, source="cctv", camera_id=state.camera_id, message="Soft miss")
            self._save_sample(state, track, camera, frame_wh, kind=FaceSample.KIND_UNMATCHED, suggested_key=None, confidence=best_score)
            message = "Possible match held for review"
        else:
            record_unknown(confidence=best_score, source="cctv", camera_id=state.camera_id, message="Unknown face")
            message = "Unknown face"
        state.last_events.appendleft(
            self._event(state, track, matched=False, staff_id=None, confidence=round(best_score, 4), message=message)
        )

    def _save_sample(self, state, track: TrackVotes, camera, frame_wh, *, kind: str, suggested_key, confidence: float, frame=None) -> None:
        from recognition.services.face_samples import crop_face, save_sample

        if track.best is None:
            return
        if frame is None:
            frame, _err = _fetch_camera_jpeg(camera, evidence=True)
        crop = None
        if frame is not None:
            crop_box = track.face_bbox or track.best[1]
            crop = crop_face(frame, _scaled_bbox(crop_box, frame_wh, frame.shape))
        save_sample(
            kind=kind,
            camera_id=state.camera_id,
            crop=crop,
            embedding=np.asarray(track.best[2], dtype=np.float32),
            suggested_key=suggested_key,
            confidence=confidence,
            quality=float(track.best[0]),
        )

    def _punch(self, state, track: TrackVotes, staff_id: int, confidence: float, event: dict, frame_wh, camera, camera_zone: str, now: float) -> None:
        from recognition.models import FaceSample
        from recognition.services.face_engine import RemoteFace, get_face_engine
        from recognition.services.reviews import record_spoof
        from users.attendance_service import AttendanceDecisionEngine
        from users.models import Attendance, Staff

        frame, _err = _fetch_camera_jpeg(camera, evidence=True)
        person_box = track.best[1] if track.best else None
        bbox = _scaled_bbox(person_box, frame_wh, frame.shape) if frame is not None else None
        face_box = _scaled_bbox(track.face_bbox, frame_wh, frame.shape) if frame is not None and track.face_bbox else None
        if frame is not None and bbox is not None:
            # Liveness of the proof frame on the ML node: a photo held up to the camera never punches.
            try:
                live = get_face_engine().check_liveness(frame, RemoteFace({"bbox": bbox}), source="cctv")
            except Exception:
                live = {"passed": True, "skipped": True}
            if not live.get("passed", True) and not live.get("skipped"):
                record_spoof(source="cctv", camera_id=state.camera_id, message=live.get("message") or "Spoof")
                track.attendance_written = True
                event.update(matched=False, staff_id=None, message=live.get("message") or "Spoof detected")
                state.last_events.appendleft(event)
                return

        gallery_key = f"staff-{staff_id}"
        state.match_cooldown[gallery_key] = now
        track.attendance_written = True
        close_old_connections()
        try:
            staff = Staff.objects.filter(pk=staff_id).select_related("user").first()
            if not staff:
                return
            decision = AttendanceDecisionEngine.process_recognition(
                staff=staff,
                confidence=confidence,
                source=Attendance.SOURCE_CCTV,
                camera_zone=camera_zone,
            )
            event["attendance"] = {
                "action": decision["action"],
                "message": decision["message"],
                "status": decision["record"].status if decision["record"] else "",
            }
            if frame is not None:
                snapshot = save_detection_snapshot(
                    staff=staff,
                    camera_id=state.camera_id,
                    camera_name=state.name,
                    frame=frame,
                    confidence=confidence,
                    attendance_action=decision["action"],
                    attendance_record=decision["record"] if decision["action"] in ("check_in", "check_out") else None,
                    bbox=face_box or bbox,
                )
                if snapshot:
                    event["snapshot"] = snapshot_to_dict(snapshot)
                    event["message"] = f"Detected on {state.name or 'Camera'}"
            logger.info(
                "Camera %s track %s: staff-%s -> %s (%.2f)",
                state.camera_id,
                track.track_id,
                staff_id,
                decision["action"],
                confidence,
            )
        finally:
            release_db()
        self._save_sample(state, track, camera, frame_wh, kind=FaceSample.KIND_PUNCH, suggested_key=gallery_key, confidence=confidence, frame=frame)
        _emit_attendance_realtime(throttle_sec=1.0)
        state.last_events.appendleft(event)

    # ---- worker loop ----------------------------------------------------------------------------

    def _refresh_gallery_size(self, state: CameraRuntimeState) -> None:
        from recognition.services.gallery_index import get_gallery_index

        close_old_connections()
        try:
            state.gallery_size = len(get_gallery_index())
        except Exception:
            logger.debug("Gallery size unavailable", exc_info=True)
        finally:
            release_db()

    def _update_preview(self, state: CameraRuntimeState, camera, payload: dict | None = None) -> None:
        frame, _err = _fetch_camera_jpeg(camera, evidence=True)
        if frame is None:
            return
        frame_wh = (
            int((payload or {}).get("frame_width") or 0),
            int((payload or {}).get("frame_height") or 0),
        )
        for det in (payload or {}).get("detections") or []:
            face_bbox = det.get("face_bbox")
            if not face_bbox:
                continue
            box = _scaled_bbox(face_bbox, frame_wh, frame.shape)
            if not box:
                continue
            x1, y1, x2, y2 = [int(v) for v in box]
            cv2.rectangle(frame, (x1, y1), (x2, y2), (255, 220, 0), 2)
            label = str(det.get("label") or "Face")
            if label.lower() in ("person", "unknown", "face") or label.lower().startswith("unknown"):
                label = "Unknown"
            cv2.putText(frame, label, (x1, max(16, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 220, 0), 2, cv2.LINE_AA)
        ok, buf = cv2.imencode(".jpg", cv2.resize(frame, (640, 360)), [int(cv2.IMWRITE_JPEG_QUALITY), 70])
        if ok:
            state.last_jpeg = buf.tobytes()

    def _run_camera(self, state: CameraRuntimeState, start_delay: float = 0.0) -> None:
        from ml.client import MLServiceError, ml_live_detections_for_camera
        from users.attendance_service import camera_attendance_zone

        if start_delay > 0 and state.stop_event.wait(start_delay):
            state.running = False
            return
        camera = _load_camera(state.camera_id)
        camera_loaded_at = time.time()
        camera_zone = camera_attendance_zone(camera) if camera is not None else "mixed"
        cooldown = _match_cooldown()
        gallery_at = 0.0
        polls = 0
        reconnect_delay = 5.0
        logger.info("Starting CCTV attendance worker for camera %s (%s) — ML live face tracks", state.camera_id, state.name)

        while not state.stop_event.is_set():
            started = time.time()
            try:
                if camera is None or started - camera_loaded_at > CAMERA_REFRESH_SECONDS:
                    camera = _load_camera(state.camera_id) or camera
                    camera_loaded_at = started
                    if camera is not None:
                        camera_zone = camera_attendance_zone(camera)
                if camera is None:
                    state.connected = False
                    state.last_error = "Camera not found"
                    state.stop_event.wait(reconnect_delay)
                    continue
                if started - gallery_at > GALLERY_REFRESH_SECONDS:
                    self._refresh_gallery_size(state)
                    gallery_at = started
                payload = ml_live_detections_for_camera(camera, include_embeddings=True)
                state.connected = True
                state.last_error = ""
                state.last_frame_at = datetime.now().isoformat(timespec="seconds")
                state.frames_processed += 1
                polls += 1
                if polls % PREVIEW_EVERY_N_POLLS == 1:
                    self._update_preview(state, camera, payload)
                self.process_detections(state, payload, started, camera=camera, camera_zone=camera_zone, cooldown=cooldown)
            except MLServiceError as exc:
                state.connected = False
                state.last_error = redact(exc) or "ML node unavailable"
                release_db()
                state.stop_event.wait(reconnect_delay)
                continue
            except Exception as exc:
                logger.exception("Camera %s error: %s", state.camera_id, redact(exc))
                state.connected = False
                state.last_error = redact(exc)
                release_db()
                state.stop_event.wait(reconnect_delay)
                continue
            state.stop_event.wait(max(0.05, self._scan_interval - (time.time() - started)))

        release_db()
        state.running = False
        state.connected = False
        logger.info("Stopped CCTV attendance worker for camera %s", state.camera_id)


_manager: CCTVWorkerManager | None = None
_manager_lock = threading.Lock()


def get_cctv_manager() -> CCTVWorkerManager:
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                _manager = CCTVWorkerManager()
    return _manager
