"""Silent-Face MiniFASNet liveness, on the same GPU providers as the face engine.

Weights (searched in order): ``ML_ANTISPOOF_DIR``, ``ml_services/models/antispoof``,
``~/.insightface/antispoof``. Without them ``evaluate`` falls back to the screen-moire check and
reports ``skipped=True``; the backend then refuses webcam / selfie punches while
RECOGNITION_REQUIRE_LIVENESS is on (fail closed).
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

import cv2
import numpy as np

from face_engine import screen_moire_score, select_gpu_providers

logger = logging.getLogger(__name__)

WEBCAM_LIVENESS_THRESHOLD = float(os.getenv("ML_LIVENESS_WEBCAM_THRESHOLD", "0.50"))
CCTV_LIVENESS_THRESHOLD = float(os.getenv("ML_LIVENESS_CCTV_THRESHOLD", "0.40"))
MOIRE_FAIL = float(os.getenv("ML_LIVENESS_MOIRE_FAIL", "0.62"))

# (name, crop scale, accepted file names). The V1SE weight ships as "4_0_0_..." in some releases.
_MODELS = (
    ("MiniFASNetV2", 2.7, ("2.7_80x80_MiniFASNetV2.onnx", "2_7_80x80_MiniFASNetV2.onnx")),
    ("MiniFASNetV1SE", 4.0, ("4.0_80x80_MiniFASNetV1SE.onnx", "4_0_0_80x80_MiniFASNetV1SE.onnx")),
)


def _weight_dirs() -> list[Path]:
    dirs = []
    configured = os.getenv("ML_ANTISPOOF_DIR", "").strip()
    if configured:
        dirs.append(Path(configured))
    dirs.append(Path(__file__).resolve().parent / "models" / "antispoof")
    dirs.append(Path.home() / ".insightface" / "antispoof")
    return dirs


def _find_model(filenames) -> Path | None:
    for folder in _weight_dirs():
        for filename in filenames:
            path = folder / filename
            if path.is_file():
                return path
    return None


class AntiSpoofChecker:
    """MiniFASNetV2 (scale 2.7) + MiniFASNetV1SE (scale 4.0)."""

    def __init__(self) -> None:
        self._sessions: list[tuple[str, float, object]] = []
        self._loaded = False
        self._load_lock = threading.Lock()
        self._run_lock = threading.Lock()

    def _ensure(self) -> bool:
        if self._loaded:
            return bool(self._sessions)
        with self._load_lock:
            if not self._loaded:
                self._load()
                self._loaded = True
        return bool(self._sessions)

    def _load(self) -> None:
        import onnxruntime as ort

        missing = []
        providers = select_gpu_providers()
        for name, scale, filenames in _MODELS:
            path = _find_model(filenames)
            if path is None:
                missing.append(f"{name} ({' or '.join(filenames)})")
                continue
            try:
                session = ort.InferenceSession(str(path), providers=providers)
            except Exception:
                logger.exception("Anti-spoof model %s failed to load from %s", name, path)
                missing.append(name)
                continue
            self._sessions.append((name, scale, session))
        if len(self._sessions) < len(_MODELS):
            logger.error(
                "Anti-spoof weights missing: %s (searched %s). Liveness cannot run; webcam/selfie "
                "punches are refused while the backend's RECOGNITION_REQUIRE_LIVENESS is on.",
                ", ".join(missing) or "unknown",
                [str(d) for d in _weight_dirs()],
            )
            self._sessions = []
            return
        logger.info("Anti-spoof ready on %s: %s", providers[0], [n for n, _, _ in self._sessions])

    @staticmethod
    def _crop(image: np.ndarray, bbox, scale: float) -> np.ndarray:
        height, width = image.shape[:2]
        x1, y1, x2, y2 = [float(v) for v in bbox[:4]]
        box_w, box_h = max(x2 - x1, 1.0), max(y2 - y1, 1.0)
        scale = min((height - 1) / box_h, min((width - 1) / box_w, scale))
        cx, cy = x1 + box_w / 2.0, y1 + box_h / 2.0
        new_w, new_h = box_w * scale, box_h * scale
        left, top = int(max(0, cx - new_w / 2.0)), int(max(0, cy - new_h / 2.0))
        right, bottom = int(min(width, cx + new_w / 2.0)), int(min(height, cy + new_h / 2.0))
        crop = image[top:bottom, left:right]
        if crop.size == 0:
            crop = image
        return cv2.resize(crop, (80, 80))

    def _score(self, image: np.ndarray, bbox) -> float:
        scores = []
        with self._run_lock:
            for _name, scale, session in self._sessions:
                blob = self._crop(image, bbox, scale).astype(np.float32).transpose(2, 0, 1)[None, ...]
                output = session.run(None, {session.get_inputs()[0].name: blob})[0]
                row = np.asarray(output, dtype=np.float32).reshape(-1)
                exp = np.exp(row - row.max())
                probs = exp / exp.sum()
                scores.append(float(probs[1]) if probs.size > 1 else float(probs[0]))
        return float(sum(scores) / len(scores)) if scores else 1.0

    def available(self) -> bool:
        return self._ensure()

    def evaluate(self, image: np.ndarray, bbox, *, source: str = "webcam") -> dict:
        crop = image
        if bbox is not None:
            height, width = image.shape[:2]
            x1, y1, x2, y2 = [int(v) for v in bbox[:4]]
            x1, y1, x2, y2 = max(0, x1), max(0, y1), min(width, x2), min(height, y2)
            if x2 > x1 and y2 > y1:
                crop = image[y1:y2, x1:x2]
        moire = screen_moire_score(crop)
        threshold = CCTV_LIVENESS_THRESHOLD if source == "cctv" else WEBCAM_LIVENESS_THRESHOLD
        if bbox is None or not self._ensure():
            passed = moire < MOIRE_FAIL
            return {
                "passed": passed,
                "skipped": True,
                "score": None,
                "moire": round(moire, 4),
                "threshold": threshold,
                "message": "Live face" if passed else "Screen replay detected",
            }
        score = self._score(image, bbox)
        passed = score >= threshold and moire < MOIRE_FAIL
        return {
            "passed": passed,
            "skipped": False,
            "score": round(score, 4),
            "moire": round(moire, 4),
            "threshold": threshold,
            "message": "Live face" if passed else "Spoof detected",
        }


_checker: AntiSpoofChecker | None = None
_checker_lock = threading.Lock()


def get_antispoof() -> AntiSpoofChecker:
    global _checker
    if _checker is None:
        with _checker_lock:
            if _checker is None:
                _checker = AntiSpoofChecker()
    return _checker
