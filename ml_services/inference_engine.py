"""Shared YOLO (person + cell phone) + face inference for API and scripts."""
from __future__ import annotations

import contextlib
import copy
import os
import threading
import time

from live_metrics import get_live_metrics
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from face_engine import face_engine_status
from face_recognizer import DEFAULT_MATCH_THRESHOLD, KnownFaceDB

BASE_DIR = Path(__file__).resolve().parent
WEIGHTS_DIR = BASE_DIR / "runs" / "train" / "stage3_finetune3" / "weights"

# People: yolo26l.pt (COCO pretrained), person class only.
# Phones: the phone_worker stage-1 detector (YOLO26x, classes face / phone, 640) trained for
# phone use — far better on small hand-held phones than COCO "cell phone". COCO class 67 is
# only the fallback when that model is missing.
YOLO_WEIGHTS_COCO = WEIGHTS_DIR / "yolo26l.pt"
PHONE_WEIGHTS_DEFAULT = BASE_DIR / "models" / "phone" / "stage1_face_phone_yolo26x.pt"

# Ultralytics can auto-download these names. Custom trained files must exist on disk.
ULTRALYTICS_NAMED_WEIGHTS = frozenset(
    {
        "yolo26n.pt",
        "yolo26s.pt",
        "yolo26m.pt",
        "yolo26l.pt",
        "yolo26x.pt",
        "yolov8n.pt",
        "yolov8s.pt",
        "yolov8m.pt",
        "yolov8l.pt",
        "yolov8x.pt",
        "yolo11n.pt",
        "yolo11s.pt",
        "yolo11m.pt",
        "yolo11l.pt",
        "yolo11x.pt",
    }
)

YOLO_WEIGHTS_ENV = os.getenv("ML_YOLO_WEIGHTS", "").strip()
PHONE_WEIGHTS_ENV = os.getenv("ML_PHONE_WEIGHTS", "").strip()

PERSON_CLASS_ID = 0
PHONE_CLASS_ID = 67
PHONE_CLASS_NAME = "cell phone"
ALLOWED_COCO_CLASS_IDS: frozenset[int] = frozenset({PERSON_CLASS_ID, PHONE_CLASS_ID})
ALLOWED_COCO_CLASS_NAMES = frozenset({"person", PHONE_CLASS_NAME})
try:
    PHONE_MIN_CONF = float(os.getenv("ML_PHONE_CONF", "0.30"))
except ValueError:
    PHONE_MIN_CONF = 0.30
try:
    PHONE_IMGSZ = max(320, int(os.getenv("ML_PHONE_IMGSZ", "640")))
except ValueError:
    PHONE_IMGSZ = 640

_yolo_coco = None
_yolo_phone = None
_phone_load_failed = False
_face_db: KnownFaceDB | None = None
_face_db_lock = threading.Lock()
_warmup_done = False
_PREDICT_LOCK = threading.Lock()
# One lock per model getter so concurrent first calls load the weights only once.
_model_load_locks = {"coco": threading.Lock(), "phone": threading.Lock()}
_cuda_status_cache: tuple[float, dict[str, Any]] | None = None
_cuda_status_lock = threading.Lock()


def gpu_predict_lock() -> threading.Lock:
    """One lock for all YOLO predicts so live + video jobs cannot deadlock the GPU."""
    return _PREDICT_LOCK


def model_predict_lock(model):
    """GPU lock for GPU models; a no-op for models that run on the CPU (ONNX pose here),
    so CPU work never holds up the GPU models."""
    if getattr(model, "runs_on_cpu", False):
        return contextlib.nullcontext()
    return _PREDICT_LOCK


def prefer_gpu() -> bool:
    """True unless ML_PREFER_GPU is explicitly disabled."""
    return os.getenv("ML_PREFER_GPU", "true").strip().lower() in ("1", "true", "yes")


def allow_cpu_fallback() -> bool:
    """Off by default: with ML_DEVICE on a GPU, a missing GPU is an error, never a silent CPU run."""
    return os.getenv("ML_GPU_CPU_FALLBACK", "false").strip().lower() in ("1", "true", "yes")


class GpuUnavailableError(RuntimeError):
    """ML_DEVICE asks for a GPU that torch cannot use and CPU fallback is disabled."""


def resolve_ml_device() -> str | int:
    """Resolve ML_DEVICE to a CUDA index or 'cpu', verifying torch CUDA availability."""
    raw = os.getenv("ML_DEVICE", "0" if prefer_gpu() else "cpu").strip().lower()
    if raw == "cpu":
        return "cpu"
    try:
        import torch

        if not torch.cuda.is_available():
            msg = "[ml] ML_DEVICE requests GPU but torch.cuda.is_available() is False"
            if not allow_cpu_fallback():
                raise GpuUnavailableError(f"{msg} — refusing to run on CPU (ML_GPU_CPU_FALLBACK=false)")
            print(f"{msg} — using CPU (ML_GPU_CPU_FALLBACK=true)")
            return "cpu"
        if raw in ("", "cuda", "gpu", "auto"):
            return 0
        idx = int(raw)
        if idx < 0 or idx >= torch.cuda.device_count():
            print(f"[ml] ML_DEVICE={raw} invalid — using cuda:0")
            return 0
        return idx
    except GpuUnavailableError:
        raise
    except Exception as exc:
        if not allow_cpu_fallback():
            raise GpuUnavailableError(f"[ml] CUDA device resolution failed ({exc}) — refusing to run on CPU") from exc
        print(f"[ml] CUDA device resolution failed ({exc}) — using CPU")
        return "cpu"


def use_gpu_half() -> bool:
    return resolve_ml_device() != "cpu"


def _list_gpus_nvidia_smi() -> list[dict[str, Any]]:
    """Full host GPU inventory via nvidia-smi (ignores CUDA_VISIBLE_DEVICES)."""
    import shutil
    import subprocess

    smi = shutil.which("nvidia-smi")
    if not smi:
        return []
    try:
        proc = subprocess.run(
            [
                smi,
                "--query-gpu=index,name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    out: list[dict[str, Any]] = []
    for line in (proc.stdout or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            idx = int(parts[0])
        except ValueError:
            continue
        name = parts[1] or f"GPU {idx}"
        row: dict[str, Any] = {"index": idx, "name": name}
        if len(parts) >= 3:
            try:
                row["total_memory_mb"] = int(float(parts[2]))
            except ValueError:
                pass
        if len(parts) >= 4:
            try:
                row["free_memory_mb"] = int(float(parts[3]))
            except ValueError:
                pass
        out.append(row)
    return out


def get_cuda_status() -> dict[str, Any]:
    """CUDA / GPU info for /health. Cached for ML_CUDA_STATUS_TTL_SEC (default 10 s).

    torch is only asked about the device this process uses (it used to enumerate every
    visible GPU and call mem_get_info on each, on every /health). The host-wide list in
    "gpus" still comes from one nvidia-smi call so the admin UI sees GPU 0 + GPU 1.
    """
    global _cuda_status_cache
    try:
        ttl = max(0.0, float(os.getenv("ML_CUDA_STATUS_TTL_SEC", "10")))
    except ValueError:
        ttl = 10.0
    now = time.monotonic()
    with _cuda_status_lock:
        cached = _cuda_status_cache
        if cached is not None and now - cached[0] < ttl:
            return copy.deepcopy(cached[1])
        info = _query_cuda_status()
        _cuda_status_cache = (now, info)
        return copy.deepcopy(info)


def _query_cuda_status() -> dict[str, Any]:
    device = resolve_ml_device()
    info: dict[str, Any] = {
        "ml_device": device,
        "cuda_available": False,
        "cuda_device_name": None,
        "cuda_device_count": 0,
        "gpus": [],
    }
    host_gpus = _list_gpus_nvidia_smi()
    try:
        import torch

        info["cuda_available"] = bool(torch.cuda.is_available())
        torch_count = int(torch.cuda.device_count()) if info["cuda_available"] else 0
        torch_gpus: list[dict[str, Any]] = []
        if info["cuda_available"] and device != "cpu":
            idx = int(device) if isinstance(device, int) else 0
            if 0 <= idx < torch_count:
                props = torch.cuda.get_device_properties(idx)
                total_mb = int(getattr(props, "total_memory", 0) or 0) // (1024 * 1024)
                free_mb = None
                try:
                    free_b, _total_b = torch.cuda.mem_get_info(idx)
                    free_mb = int(free_b) // (1024 * 1024)
                except Exception:
                    free_mb = None
                name = torch.cuda.get_device_name(idx)
                info["cuda_device_name"] = name
                torch_gpus.append(
                    {"index": idx, "name": name, "total_memory_mb": total_mb or None, "free_memory_mb": free_mb}
                )
        gpus = host_gpus or torch_gpus
        info["gpus"] = gpus
        info["cuda_device_count"] = len(host_gpus) if host_gpus else torch_count
        if not info["cuda_device_name"] and gpus:
            info["cuda_device_name"] = gpus[0].get("name")
            info["cuda_available"] = info["cuda_available"] or bool(host_gpus)
    except Exception as exc:
        info["cuda_error"] = str(exc)
        if host_gpus:
            info["gpus"] = host_gpus
            info["cuda_device_count"] = len(host_gpus)
            info["cuda_available"] = True
            info["cuda_device_name"] = host_gpus[0].get("name")
    return info


def _warmup_yolo_model(model, device: str | int, weights_label: str) -> None:
    if device == "cpu":
        return
    try:
        import torch

        dummy = np.zeros((640, 640, 3), dtype=np.uint8)
        model.predict(
            source=dummy,
            device=device,
            imgsz=640,
            half=True,
            verbose=False,
        )
        torch.cuda.synchronize()
        print(f"[ml] GPU warmup OK ({weights_label}) on cuda:{device}")
    except Exception as exc:
        print(f"[ml] GPU warmup failed for {weights_label}: {exc}")


def _resolve_path(candidate: Path) -> str | None:
    if candidate.is_file():
        return str(candidate)
    return None


def _resolve_env_path(env_value: str) -> str | None:
    if not env_value:
        return None
    candidate = Path(env_value)
    if not candidate.is_absolute():
        candidate = BASE_DIR / candidate
    return _resolve_path(candidate)


def _resolve_weights(value: str) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    local = _resolve_env_path(value)
    if local:
        return local
    candidate = Path(value)
    if candidate.is_file():
        return str(candidate)
    name = Path(value).name.lower()
    if name in ULTRALYTICS_NAMED_WEIGHTS:
        dest = candidate if candidate.is_absolute() else (BASE_DIR / value)
        dest.parent.mkdir(parents=True, exist_ok=True)
        return str(dest)
    return None


def resolve_coco_weights_path() -> str | None:
    if YOLO_WEIGHTS_ENV:
        return _resolve_weights(YOLO_WEIGHTS_ENV)
    return _resolve_path(YOLO_WEIGHTS_COCO)


def resolve_general_weights_path() -> str | None:
    """Backward-compatible alias for the COCO model weights."""
    return resolve_coco_weights_path()


def resolve_weights_path() -> str | None:
    return resolve_coco_weights_path()


def _load_yolo(weights: str):
    from ultralytics import YOLO

    device = resolve_ml_device()
    model = YOLO(weights)
    model._ml_device = device  # type: ignore[attr-defined]
    if device != "cpu":
        try:
            cuda_tag = f"cuda:{device}" if isinstance(device, int) else str(device)
            model.to(cuda_tag)
        except Exception as exc:
            print(f"[ml] model.to({device}) failed for {weights}: {exc}")
        _warmup_yolo_model(model, device, Path(weights).name)
    return model


def warmup_all_models() -> dict[str, Any]:
    """Load YOLO weights onto GPU and run a dummy inference to initialize CUDA."""
    global _warmup_done
    status = get_cuda_status()
    print(f"[ml] Device: {status.get('ml_device')} — {status.get('cuda_device_name') or 'CPU'}")
    loaders = (("coco", get_yolo_coco_model), ("phone", get_phone_model))
    for name, loader in loaders:
        try:
            model = loader()
            if model is None:
                print(f"[ml] {name} weights missing — skipped")
        except Exception as exc:
            print(f"[ml] {name} model failed to load: {exc}")
    _warmup_done = True
    status["models_warmed"] = True
    return status


def get_yolo_coco_model():
    global _yolo_coco
    if _yolo_coco is not None:
        return _yolo_coco
    with _model_load_locks["coco"]:
        if _yolo_coco is not None:
            return _yolo_coco
        weights = resolve_coco_weights_path()
        if not weights:
            return None
        try:
            _yolo_coco = _load_yolo(weights)
            return _yolo_coco
        except Exception as exc:
            print(f"[ml] COCO YOLO load failed ({weights}): {exc}")
            return None


def resolve_phone_weights_path() -> str | None:
    if PHONE_WEIGHTS_ENV:
        return _resolve_weights(PHONE_WEIGHTS_ENV)
    return _resolve_path(PHONE_WEIGHTS_DEFAULT)


def get_phone_model():
    """Stage-1 face/phone detector, or None (then COCO cell phone is used instead)."""
    global _yolo_phone, _phone_load_failed
    if _yolo_phone is not None or _phone_load_failed:
        return _yolo_phone
    with _model_load_locks["phone"]:
        if _yolo_phone is not None or _phone_load_failed:
            return _yolo_phone
        weights = resolve_phone_weights_path()
        if not weights:
            print("[ml] Phone model missing (ML_PHONE_WEIGHTS) — using COCO 'cell phone' instead.")
            _phone_load_failed = True
            return None
        try:
            model = _load_yolo(weights)
            names = {int(k): str(v).strip().lower() for k, v in (getattr(model, "names", {}) or {}).items()}
            phone_ids = [k for k, v in names.items() if v in ("phone", "cell phone", "mobile", "mobile phone")]
            if not phone_ids:
                print(f"[ml] {Path(weights).name} has no phone class ({names}) — using COCO 'cell phone'.")
                _phone_load_failed = True
                return None
            model._phone_class_ids = phone_ids  # type: ignore[attr-defined]
            _yolo_phone = model
            print(f"[ml] Phone model {Path(weights).name}: classes {names}, phone ids {phone_ids}")
            return _yolo_phone
        except Exception as exc:
            print(f"[ml] Phone model load failed ({weights}): {exc} — using COCO 'cell phone'.")
            _phone_load_failed = True
            return None


def phone_class_ids(model) -> list[int]:
    return list(getattr(model, "_phone_class_ids", None) or [])


def person_coco_classes() -> list[int]:
    """COCO classes the person detector runs: + cell phone only when there is no phone model."""
    return [PERSON_CLASS_ID] if get_phone_model() is not None else [PERSON_CLASS_ID, PHONE_CLASS_ID]


def parse_phone_result(result, *, sx: float = 1.0, sy: float = 1.0) -> list[dict[str, Any]]:
    """Phone-model result -> phone dets in the shared format (class "cell phone", id 67)."""
    out: list[dict[str, Any]] = []
    boxes = getattr(result, "boxes", None)
    if boxes is None:
        return out
    names = result.names or {}
    for box in boxes:
        cls_id = int(box.cls[0])
        if str(names.get(cls_id, "")).strip().lower() not in ("phone", "cell phone", "mobile", "mobile phone"):
            continue
        confidence = float(box.conf[0])
        if confidence < PHONE_MIN_CONF:
            continue
        x1, y1, x2, y2 = box.xyxy[0].tolist()
        out.append(
            {
                "class_id": PHONE_CLASS_ID,
                "class_name": PHONE_CLASS_NAME,
                "label": PHONE_CLASS_NAME,
                "confidence": round(confidence, 4),
                "bbox": [int(x1 * sx), int(y1 * sy), int(x2 * sx), int(y2 * sy)],
                "alert": False,
                "priority": "high",
                "model": "phone",
            }
        )
    return out


def detect_phones(image: np.ndarray, *, half: bool | None = None) -> list[dict[str, Any]]:
    """Phones on one image with the phone model ([] when it is not loaded)."""
    model = get_phone_model()
    if model is None:
        return []
    results = _predict_model(
        model, image, conf=PHONE_MIN_CONF, iou=0.45, img_size=PHONE_IMGSZ, half=half,
        classes=phone_class_ids(model),
    )
    return parse_phone_result(results[0]) if results else []


def get_yolo_general_model():
    """Backward-compatible alias for the COCO model."""
    return get_yolo_coco_model()


def get_yolo_model():
    return get_yolo_coco_model()


def get_face_db() -> KnownFaceDB:
    global _face_db
    if _face_db is None:
        with _face_db_lock:
            if _face_db is None:
                _face_db = KnownFaceDB(threshold=DEFAULT_MATCH_THRESHOLD)
    return _face_db


def reload_face_db(db_embeddings: list[dict] | None = None) -> int:
    db = get_face_db()
    if hasattr(db, "replace_embeddings"):
        # New gallery is built off to the side and swapped in at once: live recognition
        # never sees an empty gallery while the backend pushes a reload.
        db.replace_embeddings(db_embeddings or [])
    else:
        db.reload()
        db.apply_db_embeddings(db_embeddings or [])
    return len(db.known)


def extract_face_embedding(image: np.ndarray) -> dict[str, Any]:
    db = get_face_db()
    detail = db.extract_embedding_detail(image)
    if detail is None:
        raise ValueError("No face detected in image.")
    vector = db.embedding_to_list(detail["feature"])
    dim = len(vector)
    return {
        "embedding": vector,
        "dimension": dim,
        "dim": dim,
        "model": db.model,
        "quality": detail["quality"],
        "passed": bool(detail.get("passed", True)),
    }


MAX_IMAGE_SIDE = int(os.getenv("ML_MAX_IMAGE_SIDE", "8192"))


def decode_image(file_bytes: bytes) -> np.ndarray:
    """Decode an uploaded image; the header size is checked first so a huge image is never decoded."""
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(file_bytes)) as header:
            width, height = header.size
        if width <= 0 or height <= 0 or max(width, height) > MAX_IMAGE_SIDE:
            raise ValueError(f"Image is too large (max {MAX_IMAGE_SIDE}px per side).")
    except ImportError:
        pass
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Could not decode image.") from exc
    arr = np.frombuffer(file_bytes, dtype=np.uint8)
    image = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("Could not decode image.")
    return image


def is_allowed_coco_class(cls_id: int, class_name: str) -> bool:
    """True when a COCO detection is in the high/medium priority allowlist."""
    if int(cls_id) in ALLOWED_COCO_CLASS_IDS:
        return True
    name = str(class_name or "").strip().lower()
    return name in ALLOWED_COCO_CLASS_NAMES


def detection_priority(class_name: str, *, alert: bool = False) -> str:
    """'high' for people and phones (the only classes left), else 'low'."""
    name = str(class_name or "").strip().lower()
    if alert or name in ALLOWED_COCO_CLASS_NAMES:
        return "high"
    return "low"


def _predict_model(
    model,
    image: np.ndarray,
    *,
    conf: float,
    iou: float,
    img_size: int,
    half: bool | None = None,
    max_det: int = 300,
    classes: list[int] | tuple[int, ...] | None = None,
):
    device = getattr(model, "_ml_device", resolve_ml_device())
    if half is None:
        half = device != "cpu"
    kwargs: dict[str, Any] = {
        "source": image,
        "device": device,
        "conf": conf,
        "iou": iou,
        "imgsz": img_size,
        "max_det": max_det,
        "half": half,
        "verbose": False,
    }
    if classes is not None:
        kwargs["classes"] = list(classes)
    with _PREDICT_LOCK:
        return model.predict(**kwargs)


def parse_yolo_result(
    frame: np.ndarray,
    result,
    *,
    sx: float = 1.0,
    sy: float = 1.0,
    recognize_faces: bool = True,
    model_tag: str = "coco",
    face_db: KnownFaceDB | None = None,
) -> list[dict[str, Any]]:
    """YOLO result -> person / cell-phone detections (all other classes are dropped)."""
    detections: list[dict[str, Any]] = []
    if result.boxes is None:
        return detections

    names = result.names or {}
    for box in result.boxes:
        cls_id = int(box.cls[0])
        confidence = float(box.conf[0])
        x1, y1, x2, y2 = box.xyxy[0].tolist()
        bbox = [int(x1 * sx), int(y1 * sy), int(x2 * sx), int(y2 * sy)]
        yolo_name = str(names.get(cls_id, cls_id))
        if not is_allowed_coco_class(cls_id, yolo_name):
            continue
        is_phone = cls_id == PHONE_CLASS_ID or yolo_name.strip().lower() == PHONE_CLASS_NAME
        if is_phone and confidence < PHONE_MIN_CONF:
            continue
        label = yolo_name
        face_meta: dict[str, Any] | None = None

        if not is_phone and recognize_faces and face_db is not None:
            _t_face = time.perf_counter()
            face_meta = face_db.label_detection_detail(frame, cls_id, yolo_name, tuple(bbox))
            get_live_metrics().record_stage("face.call_from_coco_parse", time.perf_counter() - _t_face)
            label = face_meta["label"]
        elif cls_id == PERSON_CLASS_ID and not recognize_faces:
            label = "unknown"

        det: dict[str, Any] = {
            "class_id": cls_id,
            "class_name": yolo_name,
            "label": label,
            "confidence": round(confidence, 4),
            "bbox": bbox,
            "alert": False,
            "priority": detection_priority(yolo_name),
            "model": model_tag,
        }
        if face_meta:
            if face_meta.get("face_embedding"):
                det["face_embedding"] = face_meta["face_embedding"]
            if face_meta.get("face_match_score") is not None:
                det["face_match_score"] = face_meta["face_match_score"]
            if face_meta.get("face_match_method"):
                det["face_match_method"] = face_meta["face_match_method"]
        detections.append(det)
    return detections


def run_detection(
    image: np.ndarray,
    *,
    conf: float = 0.25,
    iou: float = 0.45,
    img_size: int = 640,
    recognize_faces: bool = True,
    half: bool = False,
    max_det: int = 300,
) -> list[dict[str, Any]]:
    """People + cell phones on one image; people holding a phone get using_phone=True."""
    from phone_use import mark_phone_users

    coco_model = get_yolo_coco_model()
    if coco_model is None:
        return []
    face_db = get_face_db() if recognize_faces else None
    detections: list[dict[str, Any]] = []
    for result in _predict_model(
        coco_model,
        image,
        conf=conf,
        iou=iou,
        img_size=img_size,
        half=half,
        max_det=max_det,
        classes=person_coco_classes(),
    ):
        detections.extend(
            parse_yolo_result(
                image,
                result,
                recognize_faces=recognize_faces,
                model_tag="coco",
                face_db=face_db,
            )
        )
    detections.extend(detect_phones(image, half=half))
    mark_phone_users(detections)
    return detections


def health_status() -> dict[str, Any]:
    coco_weights = resolve_coco_weights_path()
    db = get_face_db()
    cuda = get_cuda_status()
    return {
        "status": "ok",
        **cuda,
        "models_warmed": _warmup_done,
        "yolo_available": coco_weights is not None,
        "yolo_weights": coco_weights,
        "yolo_coco_available": coco_weights is not None,
        "yolo_coco_weights": coco_weights,
        "allowed_coco_class_ids": sorted(ALLOWED_COCO_CLASS_IDS),
        "allowed_coco_class_names": sorted(ALLOWED_COCO_CLASS_NAMES),
        "phone_min_conf": PHONE_MIN_CONF,
        "phone_model_available": resolve_phone_weights_path() is not None,
        "phone_model_weights": resolve_phone_weights_path(),
        "phone_model_loaded": _yolo_phone is not None,
        "known_faces": len(db.known),
        "face_matching": db.matching_stats(),
        "face_source": "database",
        "face_engine": face_engine_status(),
    }


def detect_image(
    image: np.ndarray,
    *,
    conf: float = 0.25,
    iou: float = 0.45,
    img_size: int = 640,
    recognize_faces: bool = True,
) -> list[dict[str, Any]]:
    return run_detection(
        image,
        conf=conf,
        iou=iou,
        img_size=img_size,
        recognize_faces=recognize_faces,
        half=use_gpu_half(),
    )


def recognize_face(image: np.ndarray) -> dict[str, Any]:
    db = get_face_db()
    result = db.recognize_with_detail(image)
    recognized = result.is_known and bool(db.known)
    return {
        "recognized": recognized,
        "identity": result.identity,
        "similarity": round(float(result.score), 4),
        "known_faces_loaded": len(db.known),
        "is_unknown_temp": result.is_unknown_temp,
        "match_method": result.match_method,
        "face_embedding": result.embedding,
        "threshold": db.threshold,
    }


def validate_human_face(image: np.ndarray) -> dict[str, Any]:
    db = get_face_db()
    if not db.has_face(image):
        return {"ok": False, "message": "No human face detected."}
    return {"ok": True, "message": "Human face detected."}
