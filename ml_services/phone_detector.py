"""CCTV mobile-phone detection: ScreenGuard v4 YOLO11x (pure ONNX) + desk-mouse veto.

Ported from the ScreenGuard v4 CCTV package (``G:\\phone cctv``). It is the only phone
detector in the system: there is no separate person-holding-a-phone ("phone use") logic.

Model: ``models/phone/detector_model.onnx`` (YOLO11x, COCO classes, dynamic batch and size;
67 = cell phone, 64 = mouse). Runs on onnxruntime only (no Ultralytics / torch).

Per frame:
1. Stage 1: one full-frame pass at ML_PHONE_IMGSZ (1280) for phones and mice.
2. Stage 2a: a phone box that overlaps a full-frame mouse box with a higher score is dropped.
3. Stage 2b: each remaining phone gets a zoomed crop (3.2x its size, at least 256 px, at the
   frame's own resolution) checked at 320 px in one batch; if the crop says "mouse" more
   strongly than "phone", the box is dropped.

Per camera (PhoneAlertState, ScreenGuard's streak hysteresis):
- phones are reported only after ML_PHONE_STREAK_ON frames in a row had one (2);
- the alert stays on until ML_PHONE_STREAK_OFF frames in a row had none (3); during those
  clear frames the last boxes are re-sent with ``stale: True`` (the backend keeps the alert
  episode open on them but never opens a new one from a stale box).

Settings (env, defaults = ScreenGuard config.yaml):
    ML_PHONE_ONNX               models/phone/detector_model.onnx
    ML_PHONE_IMGSZ              1280      full-frame size (640 / 960 / 1280 / 1600)
    ML_PHONE_CONF               0.20      minimum phone confidence
    ML_PHONE_NMS_IOU            0.45
    ML_PHONE_MOUSE_VETO         true
    ML_PHONE_VETO_CONF          0.25      mouse confidence needed to drop a phone box
    ML_PHONE_VETO_CROP_SCALE    3.2
    ML_PHONE_VETO_MIN_CROP_PX   256
    ML_PHONE_VETO_CROP_IMGSZ    320
    ML_PHONE_VETO_FULL_IOU      0.20      / ML_PHONE_VETO_FULL_CONTAIN 0.40
    ML_PHONE_VETO_CROP_IOU      0.15      / ML_PHONE_VETO_CROP_CONTAIN 0.35
    ML_PHONE_STREAK_ON          2
    ML_PHONE_STREAK_OFF         3
    ML_PHONE_ONNX_PROVIDERS     (optional) e.g. "CUDAExecutionProvider,CPUExecutionProvider"
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import cv2
import numpy as np

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ONNX = BASE_DIR / "models" / "phone" / "detector_model.onnx"

PHONE_CLASS_ID = 67
PHONE_CLASS_NAME = "cell phone"
MOUSE_CLASS_ID = 64
MODEL_TAG = "phone"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.getenv(name, str(default))))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class PhoneSettings:
    onnx_path: str
    imgsz: int
    phone_conf: float
    nms_iou: float
    veto_enabled: bool
    veto_conf: float
    crop_scale: float
    min_crop_px: int
    crop_imgsz: int
    full_overlap_iou: float
    full_overlap_contain: float
    crop_overlap_iou: float
    crop_overlap_contain: float
    streak_on: int
    streak_off: int


def load_settings() -> PhoneSettings:
    raw_path = os.getenv("ML_PHONE_ONNX", "").strip()
    path = Path(raw_path) if raw_path else DEFAULT_ONNX
    if not path.is_absolute():
        path = BASE_DIR / path
    return PhoneSettings(
        onnx_path=str(path),
        imgsz=max(320, _env_int("ML_PHONE_IMGSZ", 1280) // 32 * 32),
        phone_conf=min(0.95, max(0.01, _env_float("ML_PHONE_CONF", 0.20))),
        nms_iou=_env_float("ML_PHONE_NMS_IOU", 0.45),
        veto_enabled=_env_bool("ML_PHONE_MOUSE_VETO", True),
        veto_conf=_env_float("ML_PHONE_VETO_CONF", 0.25),
        crop_scale=_env_float("ML_PHONE_VETO_CROP_SCALE", 3.2),
        min_crop_px=max(32, _env_int("ML_PHONE_VETO_MIN_CROP_PX", 256)),
        crop_imgsz=max(160, _env_int("ML_PHONE_VETO_CROP_IMGSZ", 320) // 32 * 32),
        full_overlap_iou=_env_float("ML_PHONE_VETO_FULL_IOU", 0.20),
        full_overlap_contain=_env_float("ML_PHONE_VETO_FULL_CONTAIN", 0.40),
        crop_overlap_iou=_env_float("ML_PHONE_VETO_CROP_IOU", 0.15),
        crop_overlap_contain=_env_float("ML_PHONE_VETO_CROP_CONTAIN", 0.35),
        streak_on=max(1, _env_int("ML_PHONE_STREAK_ON", 2)),
        streak_off=max(1, _env_int("ML_PHONE_STREAK_OFF", 3)),
    )


# ——— pre / post processing (Ultralytics-compatible, from ScreenGuard detector.py) ———

def _letterbox(img: np.ndarray, new_shape: int, auto: bool = False, stride: int = 32):
    h, w = img.shape[:2]
    r = min(new_shape / max(1, h), new_shape / max(1, w))
    new_w, new_h = int(round(w * r)), int(round(h * r))
    dw, dh = float(new_shape - new_w), float(new_shape - new_h)
    if auto:  # minimal stride-32 padding (16:9 CCTV frames stay rectangular)
        dw, dh = float(np.mod(dw, stride)), float(np.mod(dh, stride))
    dw /= 2.0
    dh /= 2.0
    resized = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_LINEAR) if (w, h) != (new_w, new_h) else img
    top, bottom = int(round(dh - 0.1)), int(round(dh + 0.1))
    left, right = int(round(dw - 0.1)), int(round(dw + 0.1))
    padded = cv2.copyMakeBorder(resized, top, bottom, left, right, cv2.BORDER_CONSTANT, value=(114, 114, 114))
    return padded, r, (dw, dh)


def _preprocess(frames: Sequence[np.ndarray], imgsz: int, auto_rect: bool = False):
    """BGR uint8 frames -> [B, 3, H, W] RGB float32 in [0, 1]."""
    tensors, metas = [], []
    use_auto = auto_rect and len(frames) == 1
    for img in frames:
        h, w = img.shape[:2]
        lb, r, (dw, dh) = _letterbox(img, imgsz, auto=use_auto)
        rgb = cv2.cvtColor(lb, cv2.COLOR_BGR2RGB)
        tensors.append(np.transpose(rgb, (2, 0, 1)).astype(np.float32) * (1.0 / 255.0))
        metas.append((r, dw, dh, w, h))
    return np.ascontiguousarray(np.stack(tensors, axis=0), dtype=np.float32), metas


def _decode(raw: np.ndarray, metas, target_classes: tuple[int, ...], conf: float, iou: float):
    """YOLO11 ONNX output [B, 4+80, N] -> per frame [(xyxy, score, class_id)] (per-class NMS)."""
    out = []
    target_idx = np.array(target_classes, dtype=np.int64)
    for b_idx, (r, dw, dh, orig_w, orig_h) in enumerate(metas):
        pred = raw[b_idx]
        cls_scores = pred[4 + target_idx, :]
        keep = cls_scores.max(axis=0) >= conf
        if not np.any(keep):
            out.append([])
            continue
        boxes = pred[:4, keep].T  # cx, cy, w, h
        kept_scores = cls_scores[:, keep]
        per_frame = []
        for k_i, cid in enumerate(target_classes):
            sc = kept_scores[k_i]
            m = sc >= conf
            if not np.any(m):
                continue
            b, s = boxes[m], sc[m]
            x1 = b[:, 0] - 0.5 * b[:, 2]
            y1 = b[:, 1] - 0.5 * b[:, 3]
            bw, bh = b[:, 2], b[:, 3]
            idxs = cv2.dnn.NMSBoxes(
                np.stack([x1, y1, bw, bh], axis=1).tolist(), s.astype(float).tolist(), float(conf), float(iou)
            )
            for i in np.array(idxs).reshape(-1):
                ox1 = float(np.clip((x1[i] - dw) / r, 0.0, orig_w))
                oy1 = float(np.clip((y1[i] - dh) / r, 0.0, orig_h))
                ox2 = float(np.clip((x1[i] + bw[i] - dw) / r, 0.0, orig_w))
                oy2 = float(np.clip((y1[i] + bh[i] - dh) / r, 0.0, orig_h))
                if ox2 > ox1 + 1.0 and oy2 > oy1 + 1.0:
                    per_frame.append((np.array([ox1, oy1, ox2, oy2], dtype=np.float32), float(s[i]), int(cid)))
        out.append(per_frame)
    return out


def _overlap(a: Sequence[float], b: Sequence[float]) -> tuple[float, float]:
    """(IoU, intersection / smaller area)."""
    ix1, iy1 = max(float(a[0]), float(b[0])), max(float(a[1]), float(b[1]))
    ix2, iy2 = min(float(a[2]), float(b[2])), min(float(a[3]), float(b[3]))
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0, 0.0
    area_a = max(1.0, float(a[2] - a[0]) * float(a[3] - a[1]))
    area_b = max(1.0, float(b[2] - b[0]) * float(b[3] - b[1]))
    return inter / (area_a + area_b - inter), inter / min(area_a, area_b)


def _phone_det(box: Sequence[float], conf: float) -> dict[str, Any]:
    x1, y1, x2, y2 = (int(round(float(v))) for v in box[:4])
    return {
        "class_id": PHONE_CLASS_ID,
        "class_name": PHONE_CLASS_NAME,
        "label": PHONE_CLASS_NAME,
        "confidence": round(float(conf), 4),
        "bbox": [x1, y1, x2, y2],
        "alert": False,
        "priority": "high",
        "model": MODEL_TAG,
        "model_tag": MODEL_TAG,
    }


# ——— detector ———

def _providers() -> list[Any]:
    import onnxruntime as ort

    available = ort.get_available_providers()
    override = os.getenv("ML_PHONE_ONNX_PROVIDERS", "").strip()
    if override:
        wanted = [p.strip() for p in override.split(",") if p.strip()]
    else:
        wanted = ["CUDAExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider"]
    if os.getenv("ML_DEVICE", "").strip().lower() == "cpu":
        wanted = ["CPUExecutionProvider"]
    out: list[Any] = []
    for p in wanted:
        if p not in available:
            continue
        if p == "CUDAExecutionProvider":
            # Same GPU as the rest of this ML service (ML_DEVICE index, after CUDA_VISIBLE_DEVICES).
            raw = os.getenv("ML_DEVICE", "0").strip().lower()
            device_id = int(raw) if raw.isdigit() else 0
            out.append(("CUDAExecutionProvider", {"device_id": device_id}))
        else:
            out.append(p)
    return out or ["CPUExecutionProvider"]


class PhoneDetector:
    """YOLO11x ONNX phone detector with the 2-stage desk-mouse veto (thread-safe)."""

    def __init__(self, settings: PhoneSettings | None = None):
        import onnxruntime as ort

        self.settings = settings or load_settings()
        path = Path(self.settings.onnx_path)
        if not path.is_file():
            raise FileNotFoundError(f"Phone ONNX model not found: {path}")
        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        providers = _providers()
        if any((p[0] if isinstance(p, tuple) else p) == "DmlExecutionProvider" for p in providers):
            opts.enable_mem_pattern = False
            opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        self.session = ort.InferenceSession(str(path), sess_options=opts, providers=providers)
        self.providers = self.session.get_providers()
        self.input_name = self.session.get_inputs()[0].name
        self.output_name = self.session.get_outputs()[0].name
        # DirectML sessions are not safe to run from several threads at once.
        self._run_lock = threading.Lock() if "DmlExecutionProvider" in self.providers else None
        self.weights = str(path)
        self.warmup()

    def warmup(self) -> None:
        s = self.settings.imgsz
        self._run(np.zeros((1, 3, s, s), dtype=np.float32))

    def _run(self, tensor: np.ndarray) -> np.ndarray:
        if self._run_lock is None:
            return self.session.run([self.output_name], {self.input_name: tensor})[0]
        with self._run_lock:
            return self.session.run([self.output_name], {self.input_name: tensor})[0]

    def _batch(self, frames, imgsz: int, classes: tuple[int, ...], conf: float, auto_rect: bool = False):
        tensor, metas = _preprocess(frames, imgsz, auto_rect=auto_rect)
        return _decode(self._run(tensor), metas, classes, conf, self.settings.nms_iou)

    def detect(self, frame_bgr: np.ndarray) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """(phones, vetoed) on one BGR frame, boxes in that frame's pixels."""
        s = self.settings
        if frame_bgr is None or frame_bgr.size == 0:
            return [], []
        s1_conf = min(s.phone_conf, s.veto_conf) if s.veto_enabled else s.phone_conf
        s1_classes = (MOUSE_CLASS_ID, PHONE_CLASS_ID) if s.veto_enabled else (PHONE_CLASS_ID,)
        dets = self._batch([frame_bgr], s.imgsz, s1_classes, s1_conf, auto_rect=True)[0]

        phones = [(b, c) for b, c, cid in dets if cid == PHONE_CLASS_ID and c >= s.phone_conf]
        mice = [(b, c) for b, c, cid in dets if cid == MOUSE_CLASS_ID and c >= s.veto_conf]
        if not phones or not s.veto_enabled:
            return [_phone_det(b, c) for b, c in phones], []

        vetoed: list[dict[str, Any]] = []
        kept: list[tuple[np.ndarray, float]] = []
        for b, c in phones:  # stage 2a: full-frame mouse overlap
            best_mouse = 0.0
            for mb, mc in mice:
                iou, contain = _overlap(b, mb)
                if (iou >= s.full_overlap_iou or contain >= s.full_overlap_contain) and mc > best_mouse:
                    best_mouse = mc
            if best_mouse >= s.veto_conf and best_mouse >= c:
                vetoed.append({"bbox": [int(v) for v in b], "confidence": round(best_mouse, 4), "reason": "mouse"})
            else:
                kept.append((b, c))
        if not kept:
            return [], vetoed

        h, w = frame_bgr.shape[:2]
        crops, origins = [], []
        for b, _ in kept:  # stage 2b: zoomed crop at the frame's own resolution
            side = max(s.min_crop_px, int(round(s.crop_scale * max(1.0, float(b[2] - b[0]), float(b[3] - b[1])))))
            half = side // 2
            cx, cy = int(round(0.5 * float(b[0] + b[2]))), int(round(0.5 * float(b[1] + b[3])))
            x1, y1 = max(0, cx - half), max(0, cy - half)
            x2, y2 = min(w, x1 + side), min(h, y1 + side)
            x1, y1 = max(0, x2 - side), max(0, y2 - side)
            crop = frame_bgr[y1:y2, x1:x2]
            if crop.size == 0:
                crop = np.zeros((s.min_crop_px, s.min_crop_px, 3), dtype=np.uint8)
            crops.append(crop)
            origins.append((x1, y1))
        crop_dets = self._batch(crops, s.crop_imgsz, (MOUSE_CLASS_ID, PHONE_CLASS_ID), max(0.08, s.veto_conf - 0.05))

        out: list[dict[str, Any]] = []
        for (b, c), (ox, oy), cdets in zip(kept, origins, crop_dets):
            crop_mouse = crop_phone = 0.0
            for vb, vc, vcid in cdets:
                full = (float(vb[0] + ox), float(vb[1] + oy), float(vb[2] + ox), float(vb[3] + oy))
                iou, contain = _overlap(b, full)
                if iou < s.crop_overlap_iou and contain < s.crop_overlap_contain:
                    continue
                if vcid == MOUSE_CLASS_ID:
                    crop_mouse = max(crop_mouse, vc)
                elif vcid == PHONE_CLASS_ID:
                    crop_phone = max(crop_phone, vc)
            if crop_mouse >= s.veto_conf and crop_mouse >= crop_phone:
                vetoed.append({"bbox": [int(v) for v in b], "confidence": round(crop_mouse, 4), "reason": "mouse"})
            else:
                out.append(_phone_det(b, max(c, crop_phone)))
        return out, vetoed


_detector: PhoneDetector | None = None
_detector_error = ""
_detector_lock = threading.Lock()


def get_phone_detector() -> PhoneDetector | None:
    """The shared detector, or None when the ONNX file is missing / failed to load."""
    global _detector, _detector_error
    if _detector is not None or _detector_error:
        return _detector
    with _detector_lock:
        if _detector is not None or _detector_error:
            return _detector
        try:
            t0 = time.perf_counter()
            _detector = PhoneDetector()
            print(
                f"[phone] ScreenGuard YOLO11x ONNX loaded ({Path(_detector.weights).name}, "
                f"providers={_detector.providers}, imgsz={_detector.settings.imgsz}, "
                f"conf={_detector.settings.phone_conf}, mouse_veto={_detector.settings.veto_enabled}) "
                f"in {time.perf_counter() - t0:.1f}s"
            )
        except Exception as exc:  # noqa: BLE001 - phone detection off, the rest keeps running
            _detector_error = str(exc)
            print(f"[phone] Phone detector unavailable: {exc}")
    return _detector


def detect_phones(frame_bgr: np.ndarray) -> list[dict[str, Any]]:
    """Phones on one frame ([] when the detector is not available)."""
    det = get_phone_detector()
    if det is None:
        return []
    return det.detect(frame_bgr)[0]


def is_phone(det: dict[str, Any]) -> bool:
    name = str(det.get("class_name") or "").strip().lower()
    if name:
        return name == PHONE_CLASS_NAME
    try:
        return int(det.get("class_id", -1)) == PHONE_CLASS_ID
    except (TypeError, ValueError):
        return False


def status() -> dict[str, Any]:
    s = load_settings()
    return {
        "phone_model": "screenguard_yolo11x_onnx",
        "phone_model_weights": s.onnx_path,
        "phone_model_available": Path(s.onnx_path).is_file(),
        "phone_model_loaded": _detector is not None,
        "phone_model_error": _detector_error or None,
        "phone_model_providers": list(_detector.providers) if _detector is not None else [],
        "phone_min_conf": s.phone_conf,
        "phone_imgsz": s.imgsz,
        "phone_mouse_veto": s.veto_enabled,
        "phone_streak_on": s.streak_on,
        "phone_streak_off": s.streak_off,
    }


class PhoneAlertState:
    """ScreenGuard streak hysteresis per camera (see module doc)."""

    def __init__(self, streak_on: int | None = None, streak_off: int | None = None):
        s = load_settings()
        self.streak_on = max(1, int(streak_on if streak_on is not None else s.streak_on))
        self.streak_off = max(1, int(streak_off if streak_off is not None else s.streak_off))
        self._lock = threading.Lock()
        # camera -> [positive streak, negative streak, active, last confirmed boxes]
        self._state: dict[str, list[Any]] = {}

    def apply(self, camera_key: str, phones: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Phones to report for this frame (confirmed, or stale while the alert winds down)."""
        with self._lock:
            st = self._state.setdefault(camera_key, [0, 0, False, []])
            if phones:
                st[0] += 1
                st[1] = 0
                if st[0] >= self.streak_on:
                    st[2] = True
                if st[2]:
                    st[3] = [dict(p) for p in phones]
                    return phones
                return []
            st[1] += 1
            st[0] = 0
            if st[2] and st[1] < self.streak_off:
                return [{**p, "stale": True} for p in st[3]]
            st[2] = False
            st[3] = []
            return []

    def active(self, camera_key: str) -> bool:
        with self._lock:
            st = self._state.get(camera_key)
            return bool(st and st[2])

    def clear_camera(self, camera_key: str) -> None:
        with self._lock:
            self._state.pop(camera_key, None)
