"""Purpose-aware visibility (people / faces / phones) from YOLO detection lists."""

from __future__ import annotations

from typing import Any


PERSON_LABELS = {"person", "face"}
PHONE_LABELS = {"cell_phone"}
FACE_LABELS = {"face"}


def _label(det: dict[str, Any]) -> str:
    for key in ("class_name", "label", "name", "class", "cls_name"):
        val = det.get(key)
        if val is not None:
            return str(val).strip().lower().replace(" ", "_")
    return ""


def _conf(det: dict[str, Any]) -> float:
    for key in ("confidence", "score", "conf"):
        try:
            return float(det.get(key) or 0)
        except (TypeError, ValueError):
            continue
    return 0.0


def _bbox(det: dict[str, Any]) -> tuple[float, float, float, float] | None:
    box = det.get("bbox") or det.get("box") or det.get("xyxy")
    if isinstance(box, (list, tuple)) and len(box) >= 4:
        try:
            return float(box[0]), float(box[1]), float(box[2]), float(box[3])
        except (TypeError, ValueError):
            return None
    try:
        return (
            float(det["x1"]),
            float(det["y1"]),
            float(det["x2"]),
            float(det["y2"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def evaluate_visibility(
    detections: list[dict[str, Any]] | None,
    purposes: list[str] | None = None,
) -> dict[str, Any]:
    dets = detections or []
    purposes_l = [str(p).strip().lower() for p in (purposes or []) if str(p).strip()]

    persons = [d for d in dets if _label(d) in PERSON_LABELS]
    faces = [d for d in dets if _label(d) in FACE_LABELS]
    phones = [d for d in dets if _label(d) in PHONE_LABELS]

    person_vis = min(1.0, len(persons) * 0.35) if persons else 0.0
    face_vis = min(1.0, len(faces) * 0.4) if faces else 0.0

    # Scene empty is not always a fault — only score "expected" classes for purpose.
    expects_person = (
        any(p in {"face_recognition", "attendance", "phone_detection"} for p in purposes_l) or not purposes_l
    )
    expects_face = any(p in {"face_recognition", "attendance"} for p in purposes_l)

    return {
        "person_visibility": round(person_vis, 3),
        "face_visibility": round(face_vis, 3),
        "person_detected": bool(persons),
        "face_detected": bool(faces),
        "phone_detected": bool(phones),
        "person_count": len(persons),
        "phone_count": len(phones),
        "expects_person": expects_person,
        "expects_face": expects_face,
        "detection_count": len(dets),
    }
