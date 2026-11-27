"""The one face engine of the whole system: InsightFace (SCRFD detector + ArcFace) on the GPU.

Everything that needs a face runs through here: live labels, journeys, video search, video
analysis, staff/visitor enrollment and webcam / CCTV attendance (the Django backend calls this
node over HTTP — it has no face model of its own).

GPU only. ``init_face_engine()`` raises ``FaceEngineGpuError`` when no GPU execution provider can
run the models, and the API server refuses to start (see ``api_server.lifespan``). There is no CPU
fallback on purpose: a silent CPU fallback makes every camera slow without anyone noticing.

Providers, in order: CUDA (Linux / NVIDIA), TensorRT, DirectML (Windows). Override the order with
``ML_FACE_ONNX_PROVIDERS`` (comma-separated); CPUExecutionProvider is never accepted.
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

import cv2
import numpy as np

logger = logging.getLogger(__name__)

MODEL_NAME = os.getenv("ML_FACE_MODEL", "buffalo_l").strip() or "buffalo_l"
# Stored with every embedding so vectors from different models are never compared.
MODEL_TAG = f"insightface_{MODEL_NAME}"
# Detector input size used for normal calls. DirectML runs SCRFD at this size only.
DEFAULT_DET_SIZE = 640
# Sub-models we need: detector, ArcFace embedding, 3D landmarks (head pose). genderage is skipped.
_ALLOWED_MODULES = ["detection", "recognition", "landmark_3d_68"]

GPU_PROVIDERS = ("CUDAExecutionProvider", "TensorrtExecutionProvider", "DmlExecutionProvider")
CPU_PROVIDER = "CPUExecutionProvider"
# Providers that can run the SCRFD detector at input sizes other than 640.
_RESIZABLE_DETECTOR_PROVIDERS = ("CUDAExecutionProvider", "TensorrtExecutionProvider")


class FaceEngineGpuError(RuntimeError):
    """No GPU could run the face models. The ML node must not start on CPU."""


# --------------------------------------------------------------------------------------------
# Provider selection
# --------------------------------------------------------------------------------------------


def _preload_cuda_libraries() -> None:
    """onnxruntime-gpu >= 1.21 can reuse the CUDA / cuDNN DLLs that ship with the torch wheel."""
    try:
        import torch  # noqa: F401  (loads CUDA runtime libraries into the process)
    except Exception:
        pass
    try:
        import onnxruntime as ort

        preload = getattr(ort, "preload_dlls", None)
        if callable(preload):
            preload()
    except Exception as exc:  # pragma: no cover - depends on the installed CUDA stack
        logger.debug("onnxruntime.preload_dlls skipped: %s", exc)


def select_gpu_providers() -> list[str]:
    """GPU execution providers available to onnxruntime, best first. Raises when there is none."""
    import onnxruntime as ort

    if "CUDAExecutionProvider" in ort.get_available_providers():
        _preload_cuda_libraries()
    available = set(ort.get_available_providers())
    override = os.getenv("ML_FACE_ONNX_PROVIDERS", "").strip()
    requested = [p.strip() for p in override.split(",") if p.strip()] if override else list(GPU_PROVIDERS)
    providers = [p for p in requested if p in available and p != CPU_PROVIDER and p in GPU_PROVIDERS]
    if os.getenv("CUDA_VISIBLE_DEVICES", "").strip() in ("-1",):
        providers = [p for p in providers if p not in _RESIZABLE_DETECTOR_PROVIDERS]
    if not providers:
        raise FaceEngineGpuError(
            "No GPU execution provider for the face models (onnxruntime has "
            f"{sorted(available)}). Install onnxruntime-gpu (Linux, CUDA 12 + cuDNN 9) or "
            "onnxruntime-directml (Windows) and check the GPU driver. Refusing to run on CPU."
        )
    return providers


def _ensure_model_pack(model_name: str, root: str = "~/.insightface") -> Path:
    """Download the InsightFace model pack once (first start needs internet or a copied folder)."""
    pack_dir = Path(root).expanduser() / "models" / model_name
    if pack_dir.is_dir() and list(pack_dir.glob("*.onnx")):
        return pack_dir
    from insightface.utils.storage import ensure_available

    ensure_available("models", model_name, root=str(Path(root).expanduser()))
    if not list(pack_dir.glob("*.onnx")):
        raise FaceEngineGpuError(f"InsightFace model pack '{model_name}' has no .onnx files in {pack_dir}")
    return pack_dir


# --------------------------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------------------------


class FaceEngine:
    """Thread-safe wrapper around one InsightFace ``FaceAnalysis`` on the GPU."""

    def __init__(self) -> None:
        from insightface.app import FaceAnalysis

        self.providers = select_gpu_providers()
        _ensure_model_pack(MODEL_NAME)
        last_exc: Exception | None = None
        self.app = None
        # Try the best provider alone first, then the whole GPU chain. Never CPU.
        attempts = [[self.providers[0]]]
        if len(self.providers) > 1:
            attempts.append(list(self.providers))
        for chain in attempts:
            try:
                app = FaceAnalysis(name=MODEL_NAME, providers=chain, allowed_modules=_ALLOWED_MODULES)
                app.prepare(ctx_id=0, det_size=(DEFAULT_DET_SIZE, DEFAULT_DET_SIZE))
                self._verify_on_gpu(app)
                self.app = app
                self.providers = chain
                break
            except FaceEngineGpuError:
                raise
            except Exception as exc:
                last_exc = exc
                logger.warning("Face engine failed to load on %s: %s", chain, exc)
        if self.app is None:
            raise FaceEngineGpuError(f"Face models could not load on any GPU provider {self.providers}") from last_exc
        if "recognition" not in self.app.models or "detection" not in self.app.models:
            raise FaceEngineGpuError(f"Model pack '{MODEL_NAME}' is missing the detector or the recognizer")
        self.provider = self.providers[0]
        # One inference at a time: DirectML sessions are not safe for concurrent runs, and the
        # live workers / HTTP threads all share this one GPU engine.
        self._lock = threading.Lock()
        self._detectors: dict[int, object] = {}
        self.embedding_dim = int(getattr(self.app.models["recognition"], "output_shape", [0, 512])[1] or 512)
        logger.info("Face engine ready: %s on %s (dim %s)", MODEL_TAG, self.provider, self.embedding_dim)
        print(f"[face] InsightFace {MODEL_NAME} on {self.provider}")

    @staticmethod
    def _verify_on_gpu(app) -> None:
        """Every sub-model must run on a GPU provider (CPU listed second is onnxruntime's op fallback)."""
        on_cpu = []
        for name, model in getattr(app, "models", {}).items():
            session = getattr(model, "session", None)
            if session is None:
                continue
            active = session.get_providers()
            if not active or active[0] not in GPU_PROVIDERS:
                on_cpu.append(f"{name}={active}")
        if on_cpu:
            raise FaceEngineGpuError(f"Face sub-models fell back to CPU: {', '.join(on_cpu)}")

    # ---- detection ---------------------------------------------------------------------------

    def detect(
        self,
        image: np.ndarray,
        *,
        det_size: int | None = None,
        detect_width: int | None = None,
        max_num: int = 0,
    ) -> list:
        """Detect faces and compute landmarks, head pose and the ArcFace embedding for each.

        ``detect_width``: find faces on a downscaled copy but measure them on the full image, so a
        4K frame costs one small detection while every face keeps full-resolution detail.
        ``det_size``: detector input for this call (CUDA / TensorRT only; DirectML stays at 640).
        """
        if image is None or getattr(image, "size", 0) == 0:
            return []
        height, width = image.shape[:2]
        if height < 10 or width < 10:
            return []
        with self._lock:
            if detect_width and width > detect_width:
                scale = float(detect_width) / float(width)
                small = cv2.resize(image, (int(detect_width), max(1, round(height * scale))), interpolation=cv2.INTER_AREA)
            else:
                scale, small = 1.0, image
            detector = self._detector_for(det_size)
            bboxes, kpss = detector.detect(small, max_num=max_num, metric="default")
            if bboxes is None or bboxes.shape[0] == 0:
                return []
            if scale != 1.0:
                bboxes = bboxes.copy()
                bboxes[:, :4] /= scale
                if kpss is not None:
                    kpss = kpss / scale
            return self._build_faces(image, bboxes, kpss)

    def _detector_for(self, det_size: int | None):
        base = self.app.det_model
        if not det_size or int(det_size) == DEFAULT_DET_SIZE or self.provider not in _RESIZABLE_DETECTOR_PROVIDERS:
            return base
        size = int(det_size)
        detector = self._detectors.get(size)
        if detector is not None:
            return detector
        import onnxruntime as ort

        session = ort.InferenceSession(base.model_file, providers=self.providers)
        detector = type(base)(model_file=base.model_file, session=session)
        detector.prepare(0, input_size=(size, size), det_thresh=base.det_thresh)
        self._detectors[size] = detector
        logger.info("Face detector ready at %sx%s on %s", size, size, self.provider)
        return detector

    def _build_faces(self, image: np.ndarray, bboxes, kpss) -> list:
        from insightface.app.common import Face

        faces = []
        for i in range(bboxes.shape[0]):
            face = Face(bbox=bboxes[i, 0:4], kps=kpss[i] if kpss is not None else None, det_score=bboxes[i, 4])
            for taskname, model in self.app.models.items():
                if taskname == "detection":
                    continue
                model.get(image, face)
            faces.append(face)
        return faces

    def detect_crop(self, image: np.ndarray, *, pad_ratio: float = 0.35, max_side: int = 400) -> list:
        """``detect`` for a face / head crop. SCRFD needs some context around a face, so a tight
        crop with no faces found is retried with a grey border (boxes mapped back to ``image``)."""
        faces = self.detect(image)
        if faces or image is None or getattr(image, "size", 0) == 0:
            return faces
        height, width = image.shape[:2]
        if max(height, width) > max_side:
            return faces
        pad = max(16, int(max(height, width) * pad_ratio))
        padded = cv2.copyMakeBorder(image, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=(128, 128, 128))
        faces = self.detect(padded)
        for face in faces:
            face.bbox = face.bbox - pad
            if getattr(face, "kps", None) is not None:
                face.kps = face.kps - pad
        return faces

    def warmup(self) -> None:
        """One inference so a broken GPU fails at startup, not on the first live frame."""
        self.detect(np.zeros((DEFAULT_DET_SIZE, DEFAULT_DET_SIZE, 3), dtype=np.uint8))

    def info(self) -> dict:
        return {
            "model": MODEL_TAG,
            "provider": self.provider,
            "providers": list(self.providers),
            "device": "gpu",
            "embedding_dim": self.embedding_dim,
            "resizable_detector": self.provider in _RESIZABLE_DETECTOR_PROVIDERS,
        }


_engine: FaceEngine | None = None
_engine_lock = threading.Lock()
_engine_error: str = ""


def init_face_engine() -> FaceEngine:
    """Build + warm up the engine. Raises FaceEngineGpuError (caller decides to exit)."""
    global _engine, _engine_error
    if _engine is not None:
        return _engine
    with _engine_lock:
        if _engine is None:
            try:
                engine = FaceEngine()
                engine.warmup()
            except FaceEngineGpuError as exc:
                _engine_error = str(exc)
                raise
            except Exception as exc:
                _engine_error = str(exc)
                raise FaceEngineGpuError(f"Face engine failed to start: {exc}") from exc
            _engine = engine
    return _engine


def get_face_engine() -> FaceEngine:
    return _engine if _engine is not None else init_face_engine()


def face_engine_status() -> dict:
    if _engine is not None:
        return {"ready": True, **_engine.info()}
    return {"ready": False, "model": MODEL_TAG, "error": _engine_error}


# --------------------------------------------------------------------------------------------
# Shared helpers (pose, quality, lighting, matching) — the single copy used everywhere
# --------------------------------------------------------------------------------------------

FRONT_YAW_DEG = 12.0


def normalize(vector) -> np.ndarray | None:
    vec = np.asarray(vector, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(vec))
    if vec.size == 0 or norm <= 0.0:
        return None
    return vec / norm


def face_embedding(face) -> np.ndarray | None:
    """Unit-length ArcFace vector of an InsightFace Face."""
    emb = getattr(face, "normed_embedding", None)
    if emb is None:
        emb = getattr(face, "embedding", None)
        if emb is None:
            return None
        return normalize(emb)
    return np.asarray(emb, dtype=np.float32).reshape(-1)


def face_yaw_pitch(face) -> tuple[float, float]:
    """Signed yaw/pitch in degrees: 3D landmark pose, else a 5-point yaw estimate."""
    pose = getattr(face, "pose", None)
    if pose is not None and len(pose) >= 2:
        return float(pose[1]), float(pose[0])
    kps = getattr(face, "kps", None)
    if kps is None or len(kps) < 3:
        return 0.0, 0.0
    left_eye, right_eye, nose = (np.asarray(p, dtype=np.float32) for p in kps[:3])
    eye_dist = float(np.linalg.norm(right_eye - left_eye))
    if eye_dist < 1.0:
        return 90.0, 0.0
    offset = (float(nose[0]) - (float(left_eye[0]) + float(right_eye[0])) / 2.0) / eye_dist
    # Nose drifts ~0.35 eye-widths off centre at ~30° yaw.
    return offset * 85.0, 0.0


def yaw_bucket(yaw: float) -> str:
    """front / side_a / side_b. Not left/right: webcam previews are often mirrored."""
    if abs(yaw) < FRONT_YAW_DEG:
        return "front"
    return "side_a" if yaw > 0 else "side_b"


def clamp_box(bbox, width: int, height: int) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = [int(round(float(v))) for v in bbox[:4]]
    return max(0, x1), max(0, y1), min(width, x2), min(height, y2)


def face_crop(image: np.ndarray, bbox, pad_ratio: float = 0.0) -> np.ndarray:
    height, width = image.shape[:2]
    x1, y1, x2, y2 = [float(v) for v in bbox[:4]]
    if pad_ratio:
        bw, bh = x2 - x1, y2 - y1
        x1, y1, x2, y2 = x1 - bw * pad_ratio, y1 - bh * pad_ratio, x2 + bw * pad_ratio, y2 + bh * pad_ratio
    cx1, cy1, cx2, cy2 = clamp_box((x1, y1, x2, y2), width, height)
    return image[cy1:cy2, cx1:cx2]


def laplacian_blur(image: np.ndarray) -> float:
    if image is None or image.size == 0:
        return 0.0
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def mean_brightness(image: np.ndarray) -> float:
    if image is None or image.size == 0:
        return 0.0
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    return float(gray.mean())


# Enrollment quality gates (webcam / photo). Field names are what the frontend shows.
QUALITY_MIN_FACE_AREA_RATIO = 0.02
QUALITY_MIN_DET_SCORE = 0.5
QUALITY_MIN_BLUR_VARIANCE = 40.0


def face_quality(image: np.ndarray, face) -> dict:
    """Enrollment quality: detector score, face size, sharpness and exposure."""
    height, width = image.shape[:2]
    x1, y1, x2, y2 = clamp_box(face.bbox, width, height)
    face_w, face_h = max(x2 - x1, 1), max(y2 - y1, 1)
    face_area_ratio = (face_w * face_h) / float(max(width * height, 1))
    det_score = float(getattr(face, "det_score", 0.0))
    crop = image[y1:y2, x1:x2]
    blur_score = laplacian_blur(crop)
    exposure = mean_brightness(crop)
    checks = {
        "det_score_ok": det_score >= QUALITY_MIN_DET_SCORE,
        "face_size_ok": face_area_ratio >= QUALITY_MIN_FACE_AREA_RATIO,
        "blur_ok": blur_score >= QUALITY_MIN_BLUR_VARIANCE,
        "exposure_ok": 40.0 <= exposure <= 220.0,
    }
    return {
        "passed": all(checks.values()),
        "det_score": round(det_score, 4),
        "face_area_ratio": round(face_area_ratio, 4),
        "blur_score": round(blur_score, 2),
        "exposure": round(exposure, 2),
        "face_px": int(min(face_w, face_h)),
        "checks": checks,
        "message": _quality_message(checks),
    }


def _quality_message(checks: dict) -> str:
    if all(checks.values()):
        return "Face quality acceptable"
    if not checks["det_score_ok"]:
        return "Face detection confidence too low — move closer and face the camera"
    if not checks["face_size_ok"]:
        return "Face too small — move closer to the camera"
    if not checks["blur_ok"]:
        return "Image too blurry — hold still and improve lighting"
    if not checks["exposure_ok"]:
        return "Face is too dark or too bright — adjust the light"
    return "Face quality check failed"


def apply_clahe_bgr(image: np.ndarray) -> np.ndarray:
    lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
    lightness, green, red = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    return cv2.cvtColor(cv2.merge((clahe.apply(lightness), green, red)), cv2.COLOR_LAB2BGR)


def _gamma(image: np.ndarray, gamma: float) -> np.ndarray:
    gamma = float(np.clip(gamma, 0.2, 4.0))
    table = np.array([((i / 255.0) ** (1.0 / gamma)) * 255 for i in range(256)], dtype=np.uint8)
    return cv2.LUT(image, table)


def lighting_variants(image: np.ndarray) -> list[np.ndarray]:
    """Original photo plus gamma and CLAHE copies used at enrollment."""
    return [image, _gamma(image, 0.7), _gamma(image, 1.4), apply_clahe_bgr(image)]


def correct_exposure(image: np.ndarray) -> np.ndarray:
    mean = mean_brightness(image)
    if mean < 1.0 or mean > 254.0:
        return image
    return _gamma(image, float(np.log(0.5) / np.log(mean / 255.0)))


def screen_moire_score(image: np.ndarray) -> float:
    """High-frequency energy. A phone or monitor replay scores higher than a live face."""
    if image is None or image.size == 0:
        return 0.0
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    gray = cv2.resize(gray, (64, 64))
    magnitude = np.abs(np.fft.fftshift(np.fft.fft2(gray.astype(np.float32))))
    magnitude[28:37, 28:37] = 0
    peak = float(magnitude.max()) + 1e-6
    return float(np.clip(magnitude.mean() / peak, 0.0, 1.0))


def box_iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = [float(v) for v in a[:4]]
    bx1, by1, bx2, by2 = [float(v) for v in b[:4]]
    inter = max(0.0, min(ax2, bx2) - max(ax1, bx1)) * max(0.0, min(ay2, by2) - max(ay1, by1))
    if inter <= 0:
        return 0.0
    union = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1) + max(0.0, bx2 - bx1) * max(0.0, by2 - by1) - inter
    return inter / union if union > 0 else 0.0


def closest_face(faces, bbox, *, min_iou: float = 0.3):
    """The face in ``faces`` that is the same person as the one at ``bbox`` (or None)."""
    if not faces:
        return None
    if bbox is None:
        return max(faces, key=lambda f: float(getattr(f, "det_score", 0.0)))
    best, best_iou = None, 0.0
    for face in faces:
        iou = box_iou(face.bbox, bbox)
        if iou > best_iou:
            best, best_iou = face, iou
    return best if best_iou >= min_iou else None


def face_area(face) -> float:
    x1, y1, x2, y2 = [float(v) for v in face.bbox[:4]]
    return max(x2 - x1, 1.0) * max(y2 - y1, 1.0)
