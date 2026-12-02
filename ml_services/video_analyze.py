"""Offline video AI test: people (known staff / unknown) and cell-phone use."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Callable

import cv2

from face_recognizer import is_unknown_label
from inference_engine import (
    PERSON_CLASS_ID,
    PHONE_CLASS_ID,
    detect_phones,
    get_face_db,
    get_phone_model,
    get_yolo_coco_model,
    parse_yolo_result,
    use_gpu_half,
    _predict_model,
)
from live_stream import draw_detections
from phone_use import is_phone, mark_phone_users

PERSON_CLASSES = frozenset({"person", "face"})
GENERIC_PERSON = frozenset({"person", "face", "unknown", ""})

MAX_DURATION_SEC = float(os.getenv("ML_VIDEO_ANALYZE_MAX_DURATION", "7200"))
DETECT_IMG_SIZE = int(os.getenv("ML_VIDEO_ANALYZE_IMG_SIZE", "416"))
OUTPUT_MAX_WIDTH = int(os.getenv("ML_VIDEO_ANALYZE_MAX_WIDTH", "960"))
# Offline work shares the GPU with live cameras (live inference is NOT paused): after every
# sampled frame yield briefly, and after each batch of BATCH_FRAMES samples pause longer.
YIELD_SEC = max(0.0, float(os.getenv("ML_VIDEO_ANALYZE_YIELD_SEC", "0.02")))
BATCH_FRAMES = max(1, int(os.getenv("ML_VIDEO_ANALYZE_BATCH_FRAMES", "8")))
BATCH_PAUSE_SEC = max(0.0, float(os.getenv("ML_VIDEO_ANALYZE_BATCH_PAUSE_SEC", "0.25")))


def _norm(name: str) -> str:
    return str(name or "").strip().lower().replace("_", "-")


def _is_person(det: dict[str, Any]) -> bool:
    cls = _norm(det.get("class_name") or "")
    label = _norm(det.get("label") or "")
    return cls in PERSON_CLASSES or label in PERSON_CLASSES


def _is_known_staff(det: dict[str, Any]) -> bool:
    label = str(det.get("label") or "").strip()
    cls = _norm(det.get("class_name") or "")
    if not label or is_unknown_label(label):  # "unknown", "unknown:U0007", "person", "face"
        return False
    if _norm(label) in GENERIC_PERSON:
        return False
    return cls in PERSON_CLASSES or bool(label)


class OfflineThrottle:
    """Cooperative GPU sharing for offline jobs: short sleep per sample, longer per batch."""

    def __init__(
        self,
        *,
        yield_sec: float = YIELD_SEC,
        batch_frames: int = BATCH_FRAMES,
        batch_pause_sec: float = BATCH_PAUSE_SEC,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.yield_sec = max(0.0, float(yield_sec))
        self.batch_frames = max(1, int(batch_frames))
        self.batch_pause_sec = max(0.0, float(batch_pause_sec))
        self._sleep = sleep
        self._count = 0

    def step(self) -> None:
        self._count += 1
        if self._count % self.batch_frames == 0:
            if self.batch_pause_sec > 0:
                self._sleep(self.batch_pause_sec)
        elif self.yield_sec > 0:
            self._sleep(self.yield_sec)


class _OfflineFaceDB:
    """Shared gallery, but no live temporary-unknown IDs: offline video must not mint or touch
    the live ``unknown:Uxxxx`` cache (it would leak foreign faces into live tracking)."""

    def __init__(self, db):
        self._db = db

    def label_detection_detail(self, frame, cls_id, yolo_name, bbox):
        return self._db.label_detection_detail(frame, cls_id, yolo_name, bbox, use_unknown_cache=False)


def _shrink(frame, max_w: int = OUTPUT_MAX_WIDTH):
    h, w = frame.shape[:2]
    if w <= max_w or max_w <= 0:
        return frame
    scale = max_w / float(w)
    nw = max(2, int(w * scale) // 2 * 2)
    nh = max(2, int(h * scale) // 2 * 2)
    return cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_AREA)


def detect_selected(
    frame,
    *,
    person: bool,
    phone: bool,
    match_staff: bool,
    img_size: int = DETECT_IMG_SIZE,
) -> list[dict[str, Any]]:
    """People (+ cell phones when phone is on) on one frame; phone users get using_phone."""
    coco = get_yolo_coco_model()
    if coco is None or not (person or phone):
        return []
    # Phone use needs the people too (a phone is matched to the person holding it).
    phone_model = get_phone_model() if phone else None
    class_ids = [PERSON_CLASS_ID] + ([PHONE_CLASS_ID] if phone and phone_model is None else [])
    face_db = _OfflineFaceDB(get_face_db()) if match_staff else None
    detections: list[dict[str, Any]] = []
    for result in _predict_model(
        coco,
        frame,
        conf=0.25,
        iou=0.45,
        img_size=img_size,
        half=use_gpu_half(),
        max_det=50,
        classes=class_ids,
    ):
        detections.extend(
            parse_yolo_result(
                frame,
                result,
                recognize_faces=match_staff,
                model_tag="coco",
                face_db=face_db,
            )
        )
    if phone:
        if phone_model is not None:
            detections.extend(detect_phones(frame, half=use_gpu_half()))
        mark_phone_users(detections)
    return detections


def filter_detections(
    detections: list[dict[str, Any]],
    *,
    person: bool,
    phone: bool,
    match_staff: bool,
) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for det in detections or []:
        work = dict(det)
        if is_phone(work):
            if phone:
                kept.append(work)
            continue
        if not _is_person(work):
            continue
        # With only "phone" ticked, keep just the people who use one.
        if person or work.get("using_phone"):
            if not match_staff:
                work["label"] = str(work.get("class_name") or "person")
            kept.append(work)
    return kept


def _hit_kind(det: dict[str, Any]) -> str:
    if is_phone(det):
        return "phone"
    if _is_known_staff(det):
        return "known"
    if _is_person(det):
        return "unknown"
    return "other"


def _open_writer(path: str, fps: float, width: int, height: int) -> cv2.VideoWriter | None:
    fps = max(1.0, float(fps) or 1.0)
    for fourcc_name in ("mp4v", "avc1", "XVID"):
        writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*fourcc_name), fps, (width, height))
        if writer.isOpened():
            return writer
        writer.release()
    return None


def analyze_video_path(
    video_path: str,
    output_path: str,
    *,
    person: bool = True,
    phone: bool = True,
    match_staff: bool = True,
    sample_fps: float = 0.5,
    progress_cb: Callable[[int, str], None] | None = None,
    throttle: OfflineThrottle | None = None,
) -> dict[str, Any]:
    if not (person or phone):
        raise ValueError("Select at least one detection type.")
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise ValueError("Could not open the video file.")
    try:
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    except Exception:
        pass

    src_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0) or 25.0
    frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    duration = (frame_count / src_fps) if frame_count > 0 else 0.0
    if duration > MAX_DURATION_SEC:
        cap.release()
        raise ValueError(
            f"Video is too long ({duration / 60:.1f} min). Maximum is {MAX_DURATION_SEC / 60:.0f} minutes."
        )
    if width < 32 or height < 32:
        cap.release()
        raise ValueError("Video has an invalid frame size.")

    out_fps = max(0.5, min(float(sample_fps), 4.0))
    detect_every = max(1, int(round(src_fps / out_fps)))
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    report_frames = max(1, int(frame_count / detect_every) if frame_count > 0 else 1)

    hits: list[dict[str, Any]] = []
    frames_written = 0
    index = 0
    scanned = 0
    writer: cv2.VideoWriter | None = None
    known_staff: set[str] = set()
    counts = {"known": 0, "unknown": 0, "phone": 0}
    phone_users: set[str] = set()
    phone_use_hits = 0

    def report(pct: int, message: str) -> None:
        if progress_cb:
            progress_cb(max(1, min(99, pct)), message)

    if throttle is None:
        throttle = OfflineThrottle()
    report(4, "Opening video")
    try:
        while True:
            if index % detect_every != 0:
                if not cap.grab():
                    break
                index += 1
                continue
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            small = _shrink(frame)
            if writer is None:
                oh, ow = small.shape[:2]
                writer = _open_writer(output_path, out_fps, ow, oh)
                if writer is None:
                    raise ValueError("Could not create the tagged video file.")
            report(5 + int(90 * scanned / report_frames), f"Detecting sample {scanned + 1}…")
            do_faces = bool(match_staff and (scanned % 2 == 0))
            raw = detect_selected(small, person=person, phone=phone, match_staff=do_faces)
            boxes = filter_detections(raw, person=person, phone=phone, match_staff=match_staff)
            t = index / src_fps
            for det in boxes:
                kind = _hit_kind(det)
                label = str(det.get("label") or det.get("class_name") or kind)
                if kind == "known":
                    known_staff.add(label)
                if kind in counts:
                    counts[kind] += 1
                if det.get("using_phone"):
                    phone_use_hits += 1
                    phone_users.add(label if kind == "known" else "unknown")
                hits.append(
                    {
                        "t": round(t, 2),
                        "kind": kind,
                        "class_name": det.get("class_name"),
                        "label": label,
                        "model": det.get("model"),
                        "confidence": det.get("confidence"),
                        "bbox": det.get("bbox") or [],
                        "using_phone": bool(det.get("using_phone")),
                    }
                )
            tagged = draw_detections(small, boxes) if boxes else small
            writer.write(tagged)
            frames_written += 1
            scanned += 1
            index += 1
            throttle.step()  # let live cameras use the GPU between samples
            report(
                5 + int(90 * scanned / report_frames),
                f"Tagging {scanned} samples ({t:.0f}s / {duration:.0f}s)",
            )
    finally:
        cap.release()
        if writer is not None:
            writer.release()

    if frames_written <= 0:
        raise ValueError("No frames could be read from the video.")

    report(99, "Finishing tagged video")
    return {
        "duration_sec": round(duration or (frames_written / out_fps), 2),
        "fps": round(out_fps, 2),
        "frames_written": frames_written,
        "frames_scanned": scanned,
        "sample_fps": round(out_fps, 2),
        "hit_count": len(hits),
        "known_staff": sorted(known_staff),
        "unknown_people": counts["unknown"],
        "phones": counts["phone"],
        "phone_use_hits": phone_use_hits,
        "phone_users": sorted(phone_users),
        "hits": hits[:2000],
        "output_name": Path(output_path).name,
    }
