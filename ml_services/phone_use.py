"""Who is using a cell phone: match each detected phone to the person holding it.

A phone belongs to a person when it is at that person's hand or face:
  - with pose keypoints: phone centre near a wrist (texting / holding) or near the
    nose / ears (on a call);
  - without keypoints: phone centre inside the person box, in its upper part (hands
    and head), with most of the phone box inside the person box.

The person det gets:
    det["using_phone"] = True
    det["phone_conf"]  = 0.71         # best matching phone confidence
    det["phone_bbox"]  = [x1, y1, x2, y2]
and the phone det gets det["held"] = True.

PhoneUseHold keeps the flag on a tracked person for a short time after the phone was
last seen: phones are small and the detector misses them in some frames.
"""

from __future__ import annotations

import math
import os
import threading
import time
from typing import Any

PHONE_CLASS_NAME = "cell phone"
PHONE_CLASS_ID = 67

# COCO keypoint indices
_NOSE, _L_EAR, _R_EAR, _L_WRIST, _R_WRIST = 0, 3, 4, 9, 10


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


# Distance limits as a fraction of the person's box height
WRIST_REACH = _env_float("ML_PHONE_WRIST_REACH", 0.12)
FACE_REACH = _env_float("ML_PHONE_FACE_REACH", 0.12)
KEYPOINT_MIN_CONF = _env_float("ML_PHONE_KEYPOINT_CONF", 0.30)
# Box-only fallback: phone centre must be in the top part of the person box
BOX_UPPER_FRAC = _env_float("ML_PHONE_BOX_UPPER_FRAC", 0.70)
BOX_MIN_INSIDE = _env_float("ML_PHONE_BOX_MIN_INSIDE", 0.50)
HOLD_SEC = _env_float("ML_PHONE_HOLD_SEC", 3.0)


def is_phone(det: dict[str, Any]) -> bool:
    name = str(det.get("class_name") or "").strip().lower()
    try:
        cls_id = int(det.get("class_id", -1))
    except (TypeError, ValueError):
        cls_id = -1
    return name == PHONE_CLASS_NAME or (cls_id == PHONE_CLASS_ID and name in ("", PHONE_CLASS_NAME))


def _is_person(det: dict[str, Any]) -> bool:
    name = str(det.get("class_name") or "").strip().lower()
    if name:
        return name == "person"
    try:
        return int(det.get("class_id", -1)) == 0
    except (TypeError, ValueError):
        return False


def _box(det: dict[str, Any]) -> tuple[float, float, float, float] | None:
    b = det.get("bbox") or []
    if len(b) < 4:
        return None
    x1, y1, x2, y2 = (float(v) for v in b[:4])
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


def _keypoint(det: dict[str, Any], idx: int) -> tuple[float, float] | None:
    kps = det.get("keypoints") or []
    if idx >= len(kps):
        return None
    kp = kps[idx]
    if len(kp) < 3 or float(kp[2]) < KEYPOINT_MIN_CONF:
        return None
    return float(kp[0]), float(kp[1])


def _inside_fraction(inner: tuple[float, float, float, float], outer: tuple[float, float, float, float]) -> float:
    ix1, iy1 = max(inner[0], outer[0]), max(inner[1], outer[1])
    ix2, iy2 = min(inner[2], outer[2]), min(inner[3], outer[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    area = (inner[2] - inner[0]) * (inner[3] - inner[1])
    return inter / area if area > 0 else 0.0


def phone_person_score(phone: dict[str, Any], person: dict[str, Any]) -> float | None:
    """Lower is closer. None = this phone is not at this person's hand or face."""
    pb, hb = _box(phone), _box(person)
    if pb is None or hb is None:
        return None
    cx, cy = (pb[0] + pb[2]) / 2.0, (pb[1] + pb[3]) / 2.0
    height = hb[3] - hb[1]
    phone_half_diag = math.hypot(pb[2] - pb[0], pb[3] - pb[1]) / 2.0

    best: float | None = None
    used_keypoints = False
    for idx, reach in ((_L_WRIST, WRIST_REACH), (_R_WRIST, WRIST_REACH), (_NOSE, FACE_REACH),
                       (_L_EAR, FACE_REACH), (_R_EAR, FACE_REACH)):
        kp = _keypoint(person, idx)
        if kp is None:
            continue
        used_keypoints = True
        limit = reach * height + phone_half_diag
        dist = math.hypot(cx - kp[0], cy - kp[1])
        if dist <= limit:
            score = dist / max(limit, 1e-6)
            best = score if best is None else min(best, score)
    if used_keypoints:
        return best

    # No usable keypoints: box geometry only.
    if not (hb[0] <= cx <= hb[2] and hb[1] <= cy <= hb[1] + BOX_UPPER_FRAC * height):
        return None
    if _inside_fraction(pb, hb) < BOX_MIN_INSIDE:
        return None
    # Prefer the person whose box centre is nearest the phone (crowded scenes).
    hx, hy = (hb[0] + hb[2]) / 2.0, (hb[1] + hb[3]) / 2.0
    return 1.0 + math.hypot(cx - hx, cy - hy) / max(height, 1e-6)


def mark_phone_users(detections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Set using_phone on people holding a detected phone (in place; also returned)."""
    people = [d for d in detections if _is_person(d)]
    phones = [d for d in detections if is_phone(d)]
    for p in people:
        for key in ("using_phone", "phone_conf", "phone_bbox"):
            p.pop(key, None)
    for ph in phones:
        ph.pop("held", None)
        best_person = None
        best_score: float | None = None
        for p in people:
            score = phone_person_score(ph, p)
            if score is not None and (best_score is None or score < best_score):
                best_person, best_score = p, score
        if best_person is None:
            continue
        ph["held"] = True
        conf = float(ph.get("confidence") or 0.0)
        if conf >= float(best_person.get("phone_conf") or 0.0):
            best_person["using_phone"] = True
            best_person["phone_conf"] = round(conf, 4)
            best_person["phone_bbox"] = list(ph.get("bbox") or [])
    return detections


class PhoneUseHold:
    """Keep using_phone on a tracked person for HOLD_SEC after the phone was last seen."""

    def __init__(self, hold_sec: float = HOLD_SEC) -> None:
        self.hold_sec = max(0.0, float(hold_sec))
        self._seen: dict[tuple[str, int], tuple[float, float, list[float]]] = {}
        self._lock = threading.Lock()

    def apply(self, camera_key: str, detections: list[dict[str, Any]], now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            for det in detections:
                if not _is_person(det):
                    continue
                tid = det.get("track_id")
                if tid is None:
                    continue
                key = (camera_key, int(tid))
                if det.get("using_phone"):
                    self._seen[key] = (now, float(det.get("phone_conf") or 0.0), list(det.get("phone_bbox") or []))
                    continue
                last = self._seen.get(key)
                if last is not None and now - last[0] <= self.hold_sec:
                    det["using_phone"] = True
                    det["phone_conf"] = last[1]
                    det["phone_bbox"] = last[2]
                    det["phone_held_over"] = True
            if len(self._seen) > 4096:
                cutoff = now - self.hold_sec
                self._seen = {k: v for k, v in self._seen.items() if v[0] >= cutoff}

    def clear_camera(self, camera_key: str) -> None:
        with self._lock:
            self._seen = {k: v for k, v in self._seen.items() if k[0] != camera_key}
