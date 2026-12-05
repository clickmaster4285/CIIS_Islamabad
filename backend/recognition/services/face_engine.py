"""Face engine facade for the backend. The backend has NO face model of its own.

Detection, embeddings (InsightFace buffalo_l / ArcFace 512-d), head pose, quality and liveness are
computed once, on the GPU, by the ML node (``ml_services/face_engine.py``) via
``POST /faces/analyze``. This module keeps the methods the views, enrollment, visitor faces and the
identity gallery always called, and adds the backend's own policy on top: thresholds, the staff
gallery match (``gallery_index``), the review / unknown queues and the fail-closed liveness rule.

When no ML node answers, calls raise ``FaceEngineUnavailable`` (HTTP 503 in API views).
"""

from __future__ import annotations

import base64
import io
import logging
import threading
from pathlib import Path

import cv2
import numpy as np
from django.conf import settings
from PIL import Image
from rest_framework.exceptions import APIException

logger = logging.getLogger(__name__)

_engine = None
_engine_lock = threading.Lock()

MODEL_NAME = "insightface_buffalo_l"
MODEL_VERSION = "InsightFace_v1_multi_light"
ENROLL_MAX_YAW_DEG = 40.0
ENROLL_MAX_PITCH_DEG = 30.0
# Backwards-compatible module constants (settings override at match time)
SIMILARITY_THRESHOLD = 0.45
CCTV_SIMILARITY_THRESHOLD = 0.38


class FaceEngineUnavailable(APIException):
    """No ML node could analyse the image (all unreachable / failing)."""

    status_code = 503
    default_detail = "Face recognition engine (ML server) is unavailable. Check that the ML service is running."
    default_code = "face_engine_unavailable"


def _webcam_threshold() -> float:
    return float(getattr(settings, "ATTENDANCE_WEBCAM_SIMILARITY_THRESHOLD", 0.45))


def _cctv_threshold() -> float:
    return float(getattr(settings, "ATTENDANCE_CCTV_SIMILARITY_THRESHOLD", 0.38))


def _max_image_side() -> int:
    return max(640, int(getattr(settings, "RECOGNITION_MAX_IMAGE_SIDE", 4096)))


def _max_image_bytes() -> int:
    return max(1_000_000, int(getattr(settings, "RECOGNITION_MAX_IMAGE_BYTES", 8 * 1024 * 1024)))


def liveness_required() -> bool:
    """Fail closed: refuse a selfie / identify punch when no liveness model could run."""
    return bool(getattr(settings, "RECOGNITION_REQUIRE_LIVENESS", True))


# Staff photos: the main face must be at least this share of the photo's shorter side. Real staff
# photos measure 0.23-0.32 (face 50-70 cm away); people in the background measure 0.12 or less.
CLARITY_MIN_FACE_SIDE = 0.16
# A face partly covered (hand, mask, phone) is still detected, but with lower detector confidence
# and a weaker ArcFace embedding (smaller norm). Real staff photos measure score 0.79-0.91 and
# norm 21.3-24.1; a hand over the eyes/nose or most of the face drops to 0.56-0.73 or 13-18.
CLARITY_MIN_DET_SCORE = 0.70
CLARITY_MIN_EMBEDDING_NORM = 19.0
# Laplacian variance on the face crop below this = blurred photo.
CLARITY_MIN_BLUR_VARIANCE = float(
    getattr(settings, "ATTENDANCE_CCTV_MIN_BLUR", 20))


class RemoteFace:
    """One face from ``/faces/analyze``, shaped like an InsightFace ``Face`` for existing callers."""

    __slots__ = ("bbox", "kps", "det_score", "embedding",
                 "normed_embedding", "embedding_norm", "pose", "quality", "liveness")

    def __init__(self, data: dict):
        self.bbox = np.asarray(data.get("bbox") or [
                               0, 0, 0, 0], dtype=np.float32)
        kps = data.get("kps") or []
        self.kps = np.asarray(kps, dtype=np.float32) if kps else None
        self.det_score = float(data.get("det_score") or 0.0)
        emb = np.asarray(data.get("embedding") or [], dtype=np.float32)
        self.embedding = emb if emb.size else None
        self.normed_embedding = self.embedding
        # Raw ArcFace vector length from the ML node (the embedding itself is unit-length).
        raw_norm = data.get("embedding_norm")
        try:
            self.embedding_norm = float(raw_norm) if raw_norm is not None else None
        except (TypeError, ValueError):
            self.embedding_norm = None
        pose = data.get("pose") or {}
        # InsightFace order: [pitch, yaw, roll]
        self.pose = np.asarray([float(pose.get("pitch", 0.0)), float(
            pose.get("yaw", 0.0)), 0.0], dtype=np.float32)
        self.quality = dict(data.get("quality") or {})
        self.liveness = data.get("liveness")

    @property
    def yaw(self) -> float:
        return float(self.pose[1])

    @property
    def pitch(self) -> float:
        return float(self.pose[0])


def yaw_bucket(yaw: float, front_deg: float = 12.0) -> str:
    """front / side_a / side_b. Not left/right: webcam previews are often mirrored."""
    if abs(yaw) < front_deg:
        return "front"
    return "side_a" if yaw > 0 else "side_b"


def _box_iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = [float(v) for v in a[:4]]
    bx1, by1, bx2, by2 = [float(v) for v in b[:4]]
    inter = max(0.0, min(ax2, bx2) - max(ax1, bx1)) * \
        max(0.0, min(ay2, by2) - max(ay1, by1))
    union = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1) + \
        max(0.0, bx2 - bx1) * max(0.0, by2 - by1) - inter
    return inter / union if union > 0 else 0.0


def _face_area(face) -> float:
    x1, y1, x2, y2 = [float(v) for v in face.bbox[:4]]
    return max(x2 - x1, 1.0) * max(y2 - y1, 1.0)


def _raw_embedding_norm(face) -> float | None:
    """Raw (un-normalised) ArcFace length of a face, or None when it is not known."""
    reported = getattr(face, "embedding_norm", None)
    if reported is not None:
        return float(reported)
    embedding = getattr(face, "embedding", None)
    if embedding is None:
        return None
    norm = float(np.linalg.norm(embedding))
    # ~1.0 = an already-normalised vector: its length says nothing about covering.
    return None if norm < 2.0 else norm


class FaceEngine:
    """HTTP client of the ML node's GPU face engine, with the backend's matching policy."""

    def __init__(self):
        self._lock = threading.Lock()

    # ---- image decoding (local: no model involved) --------------------------------------------

    @staticmethod
    def decode_image(image_bytes: bytes) -> np.ndarray:
        """Decode an uploaded photo. Size is checked from the header first, so a huge image is never decoded."""
        if not image_bytes:
            raise ValueError("Invalid image data")
        if len(image_bytes) > _max_image_bytes():
            raise ValueError("Image file is too large")
        try:
            with Image.open(io.BytesIO(image_bytes)) as header:
                width, height = header.size
        except Exception as exc:
            raise ValueError("Invalid image data") from exc
        max_side = _max_image_side()
        if width <= 0 or height <= 0 or width > max_side or height > max_side:
            raise ValueError(f"Image is too large (max {max_side}px per side)")
        image = cv2.imdecode(np.frombuffer(
            image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError("Invalid image data")
        return image

    @staticmethod
    def decode_base64(data: str) -> np.ndarray:
        if "," in data:
            data = data.split(",", 1)[1]
        # base64 is 4/3 of the binary size; refuse oversized payloads before decoding anything.
        if len(data) > (_max_image_bytes() * 4) // 3 + 16:
            raise ValueError("Image file is too large")
        try:
            raw = base64.b64decode(data)
        except Exception as exc:
            raise ValueError("Invalid image data") from exc
        return FaceEngine.decode_image(raw)

    @staticmethod
    def resize_max(image: np.ndarray, max_side: int = 640) -> np.ndarray:
        h, w = image.shape[:2]
        side = max(h, w)
        if side <= max_side:
            return image
        scale = max_side / side
        return cv2.resize(image, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)

    # ---- the ML node call ---------------------------------------------------------------------

    def analyze(
        self,
        image: np.ndarray,
        *,
        max_faces: int = 0,
        detect_width: int = 0,
        det_size: int = 0,
        liveness: str = "off",
        enhance: bool = False,
        variants: bool = False,
    ) -> dict:
        """Raw ``/faces/analyze`` result for a BGR image (faces as dicts)."""
        from ml.client import MLServiceError, ml_analyze_faces

        ok, buf = cv2.imencode(
            ".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
        if not ok:
            raise ValueError("Invalid image data")
        try:
            return ml_analyze_faces(
                buf.tobytes(),
                max_faces=max_faces,
                detect_width=detect_width,
                det_size=det_size,
                liveness=liveness,
                enhance=enhance,
                variants=variants,
            )
        except MLServiceError as exc:
            if getattr(exc, "status_code", None) in (400, 413, 415, 422):
                raise ValueError(str(exc)) from exc
            logger.error("Face analysis unavailable: %s", exc)
            raise FaceEngineUnavailable() from exc

    def detect_faces(self, image: np.ndarray, det_size: int | None = None, detect_width: int | None = None):
        """Faces in the image (largest first), each with bbox / kps / det_score / embedding / pose / quality."""
        result = self.analyze(image, det_size=int(
            det_size or 0), detect_width=int(detect_width or 0))
        return [RemoteFace(f) for f in result.get("faces") or []]

    def get_single_face(self, image: np.ndarray, allow_largest: bool = False, *, faces=None):
        faces = self.detect_faces(image) if faces is None else faces
        if not faces:
            return None, "No face detected"
        if len(faces) > 1 and not allow_largest:
            return None, "Multiple faces detected — only one person allowed"
        if len(faces) == 1:
            return faces[0], None
        return max(faces, key=_face_area), None

    def extract_embedding(self, image: np.ndarray) -> np.ndarray | None:
        face, error = self.get_single_face(image, allow_largest=True)
        if error:
            return None
        return face.embedding

    def check_clarity(self, image: np.ndarray) -> dict:
        """Staff photos (Add / Edit Staff) and building the attendance face: the ONLY check is
        "is the photo blurred". Sharpness is measured on the face when one is found, otherwise
        on the whole photo, plus two face rules:
        - the staff member's face must be found, uncovered and close enough: the biggest face must
          be at least CLARITY_MIN_FACE_SIDE of the photo's shorter side. A covered face is not
          detected, so only small background faces are left and the photo is rejected;
        - the face must not be covered: low detector confidence or a weak embedding (hand, mask,
          phone in front of the face) rejects it;
        - only one person: a second face at least a third the size of the main one rejects it
          (tiny faces far in the background are ignored).
        No pose, light or liveness rules."""
        small = self.resize_max(image, 640)
        faces = self.detect_faces(small)

        def face_area(f):
            x1, y1, x2, y2 = f.bbox
            return max(float(x2 - x1), 1.0) * max(float(y2 - y1), 1.0)

        face = max(faces, key=face_area) if faces else None

        def rejected(message: str) -> dict:
            return {"passed": False, "message": message, "image": small, "blur_score": 0.0,
                    "face_found": face is not None, "faces": len(faces)}

        if face is None:
            return rejected("No face found. Face the camera and do not cover your face")
        h, w = small.shape[:2]
        if float(face.bbox[2] - face.bbox[0]) < CLARITY_MIN_FACE_SIDE * min(h, w):
            return rejected(
                "The staff member's face is not clearly visible. Uncover the face and sit 50–70 cm from the camera"
            )
        score = float(getattr(face, "det_score", 1.0))
        # Only the RAW ArcFace length means anything here. The ML node sends a unit-length
        # embedding (always 1.0), which used to fail this check for every face; when the raw
        # length is not reported, the detector score alone decides.
        emb_norm = _raw_embedding_norm(face)
        if score < CLARITY_MIN_DET_SCORE or (emb_norm is not None and emb_norm < CLARITY_MIN_EMBEDDING_NORM):
            return rejected(
                "covered or hidden. Remove hands, mask or anything in front of the face"
            )
        if face is not None:
            main_area = face_area(face)
            people = sum(1 for f in faces if face_area(f) >= main_area / 3.0)
            if people > 1:
                return {
                    "passed": False,
                    "message": "More than one person in the photo. Only the staff member should be in the frame",
                    "image": small,
                    "blur_score": 0.0,
                    "face_found": True,
                    "faces": people,
                }
        region = small
        if face is not None:
            h, w = small.shape[:2]
            x1, y1, x2, y2 = [int(v) for v in face.bbox]
            crop = small[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]
            if crop.size:
                region = crop
        blur_score = float(cv2.Laplacian(cv2.cvtColor(
            region, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
        passed = blur_score >= CLARITY_MIN_BLUR_VARIANCE
        return {
            "passed": passed,
            "message": "" if passed else "Image is blurred. Hold still and take it again",
            "image": small,
            "blur_score": round(blur_score, 2),
            "face_found": face is not None,
        }

    # ---- enrollment ---------------------------------------------------------------------------

    def check_quality(self, image: np.ndarray) -> dict:
        """Webcam enrollment capture: quality, pose and liveness of the single (largest) face."""
        small = self.resize_max(image, 640)
        result = self.analyze(small, liveness="webcam")
        faces = [RemoteFace(f) for f in result.get("faces") or []]
        face, error = self.get_single_face(
            small, allow_largest=True, faces=faces)
        if error:
            return {"passed": False, "message": error}
        quality = dict(face.quality)
        quality["bbox"] = face.bbox.astype(int).tolist()
        quality["image"] = small
        quality["pose"] = {"yaw": round(face.yaw, 1), "pitch": round(
            face.pitch, 1), "bucket": yaw_bucket(face.yaw)}
        if quality.get("passed") and (abs(face.yaw) > ENROLL_MAX_YAW_DEG or abs(face.pitch) > ENROLL_MAX_PITCH_DEG):
            # Slight turns help CCTV matching; profiles make poor templates.
            quality["passed"] = False
            quality["message"] = "Head turned too far — turn back toward the camera a little"
        if quality.get("passed"):
            liveness = face.liveness or {"passed": True, "skipped": True}
            quality["liveness"] = liveness
            if not liveness.get("passed", True):
                quality["passed"] = False
                quality["message"] = liveness.get(
                    "message") or "Spoof detected"
        return quality

    def check_liveness(self, image: np.ndarray, face, *, source: str = "webcam") -> dict:
        """Liveness of ``face`` in ``image`` (uses the value analyze already returned when present)."""
        existing = getattr(face, "liveness", None)
        if isinstance(existing, dict):
            return existing
        result = self.analyze(image, liveness=source)
        faces = [RemoteFace(f) for f in result.get("faces") or []]
        if not faces:
            return {"passed": False, "skipped": True, "score": None, "message": "No face detected"}
        target = getattr(face, "bbox", None)
        best = faces[0]
        if target is not None:
            best = max(faces, key=lambda f: _box_iou(f.bbox, target))
        return best.liveness or {"passed": True, "skipped": True, "score": None}

    def generate_embeddings_from_folder(self, folder_path: Path) -> list[np.ndarray]:
        """Embeddings of every enrollment photo under its lighting variants (gamma / CLAHE)."""
        embeddings: list[np.ndarray] = []
        for img_path in sorted(Path(folder_path).glob("*.jpg")):
            image = cv2.imread(str(img_path))
            if image is None:
                continue
            result = self.analyze(self.resize_max(
                image, 640), max_faces=1, variants=True)
            for vector in result.get("variant_embeddings") or []:
                embeddings.append(np.asarray(vector, dtype=np.float32))
        return embeddings

    def train_enrollment(self, enrollment, folder: Path, *, required: int) -> dict:
        from recognition.services.gallery_index import invalidate_gallery

        source_images = len(list(folder.glob("*.jpg")))
        embeddings = self.generate_embeddings_from_folder(folder)
        if source_images < required or len(embeddings) < required:
            return {
                "trained": False,
                "error": (
                    f"Only {source_images} photos and {len(embeddings)} face vectors. "
                    "Recapture with better quality."
                ),
                "images_used": source_images,
            }
        mean_embedding = self.average_embedding(embeddings)
        enrollment.embedding = mean_embedding
        enrollment.embeddings = [emb.tolist() for emb in embeddings]
        enrollment.is_trained = True
        enrollment.is_enrolled = True
        enrollment.model_version = MODEL_VERSION
        enrollment.save(update_fields=[
                        "embedding", "embeddings", "is_trained", "is_enrolled", "model_version", "updated_at"])
        invalidate_gallery()
        try:
            from identity.services.gallery import rebuild_enrollment_entries

            rebuild_enrollment_entries(enrollment.staff, self, folder)
        except Exception:
            logger.warning("Identity gallery rebuild skipped for staff %s",
                           enrollment.staff_id, exc_info=True)
        try:
            from ml.face_sync import push_face_embeddings_to_ml

            push_face_embeddings_to_ml()
        except Exception:
            logger.warning(
                "Could not push the updated face gallery to the ML node", exc_info=True)
        return {
            "trained": True,
            "embedding_dim": len(mean_embedding),
            "images_used": source_images,
            "vectors": len(embeddings),
        }

    # ---- matching (backend policy: thresholds, margin, review queue) --------------------------

    def match_probe(self, embedding, *, source: str = "webcam") -> dict:
        from recognition.services.gallery_index import best_match, get_gallery_index

        threshold = _cctv_threshold() if source == "cctv" else _webcam_threshold()
        return best_match(embedding, get_gallery_index(), threshold=threshold)

    def identify_from_image(
        self,
        image: np.ndarray,
        gallery: dict[str, list[float]] | None = None,
        threshold: float | None = None,
        source: str = "webcam",
    ) -> dict:
        from recognition.services.reviews import record_spoof, record_unknown

        del gallery  # live search uses GalleryIndex
        small = self.resize_max(image, 640)
        # One GPU call: detection (CLAHE retry on dim frames, relight), embedding and liveness.
        result = self.analyze(small, liveness="cctv" if source ==
                              "cctv" else "webcam", enhance=True)
        faces = [RemoteFace(f) for f in result.get("faces") or []]
        face, error = self.get_single_face(
            small, allow_largest=True, faces=faces)
        if error:
            record_unknown(source=source, message=error)
            return {"matched": False, "message": error, "confidence": 0.0}

        liveness = face.liveness or {
            "passed": True, "skipped": True, "score": None}
        if liveness.get("skipped") and liveness.get("passed", True) and liveness_required():
            # Fail closed: without the liveness model a printed photo would punch attendance.
            return {
                "matched": False,
                "message": "Liveness check unavailable — attendance not marked. Ask IT to install the anti-spoof models on the ML server.",
                "confidence": 0.0,
                "liveness_unavailable": True,
                "liveness": liveness,
            }
        if not liveness.get("passed", True):
            record_spoof(source=source, message=liveness.get(
                "message") or "Spoof")
            return {
                "matched": False,
                "message": liveness.get("message") or "Spoof detected",
                "confidence": 0.0,
                "spoof": True,
                "liveness": liveness,
            }
        if face.embedding is None:
            record_unknown(source=source, message="No face embedding")
            return {"matched": False, "message": "No face detected", "confidence": 0.0}
        if threshold is not None:
            from recognition.services.gallery_index import best_match, get_gallery_index

            match = best_match(
                face.embedding, get_gallery_index(), threshold=threshold)
        else:
            match = self.match_probe(face.embedding, source=source)
        return self._match_result(match, source=source)

    @staticmethod
    def _match_result(match: dict, *, source: str, camera_id: int | None = None) -> dict:
        from recognition.services.reviews import enqueue_match_review, record_unknown

        confidence = round(float(match.get("confidence") or 0.0), 4)
        gallery_key = match.get("gallery_key")
        if gallery_key:
            staff_id = int(gallery_key.replace("staff-", "")
                           ) if str(gallery_key).startswith("staff-") else None
            return {
                "matched": True,
                "gallery_key": gallery_key,
                "staff_id": staff_id,
                "confidence": confidence,
                "message": "Face recognized",
            }
        if match.get("ambiguous"):
            enqueue_match_review(confidence=confidence, source=source,
                                 camera_id=camera_id, message="Ambiguous match")
            return {"matched": False, "confidence": confidence, "message": "Ambiguous face — not marked"}
        if match.get("soft_miss"):
            enqueue_match_review(confidence=confidence,
                                 source=source, camera_id=camera_id)
            return {"matched": False, "confidence": confidence, "message": "Possible match held for review"}
        record_unknown(confidence=confidence, source=source,
                       camera_id=camera_id, message="Unknown face")
        return {"matched": False, "confidence": confidence, "message": "Unknown face"}

    @staticmethod
    def average_embedding(embeddings: list[np.ndarray]) -> list[float]:
        if not embeddings:
            return []
        mean = np.mean(np.stack(embeddings), axis=0)
        norm = np.linalg.norm(mean)
        if norm > 0:
            mean = mean / norm
        return mean.tolist()

    @staticmethod
    def match_embedding(
        probe: np.ndarray | list[float],
        gallery: dict[str, list[float]],
        threshold: float | None = None,
    ) -> tuple[str | None, float]:
        """Best cosine match in a {key: vector} gallery (vectors of another size are skipped)."""
        if not gallery:
            return None, 0.0
        min_sim = _webcam_threshold() if threshold is None else threshold
        probe_vec = np.asarray(probe, dtype=np.float32).reshape(-1)
        norm = np.linalg.norm(probe_vec)
        if norm == 0:
            return None, 0.0
        probe_vec = probe_vec / norm
        best_id, best_sim = None, -1.0
        for key, stored in gallery.items():
            stored_vec = np.asarray(stored, dtype=np.float32).reshape(-1)
            stored_norm = np.linalg.norm(stored_vec)
            if stored_norm == 0 or stored_vec.size != probe_vec.size:
                continue
            sim = float(np.dot(probe_vec, stored_vec / stored_norm))
            if sim > best_sim:
                best_sim, best_id = sim, key
        if best_sim >= min_sim:
            return best_id, best_sim
        return None, best_sim

    # ---- files --------------------------------------------------------------------------------

    @staticmethod
    def save_dataset_image(image: np.ndarray, folder: Path, index: int, *, unique: bool = False) -> Path:
        """``unique`` adds a random suffix so two concurrent captures can never overwrite each other."""
        folder.mkdir(parents=True, exist_ok=True)
        if unique:
            import uuid

            path = folder / f"face_{index:03d}_{uuid.uuid4().hex[:8]}.jpg"
        else:
            path = folder / f"face_{index:03d}.jpg"
        cv2.imwrite(str(path), image)
        return path

    @staticmethod
    def save_profile_image(image: np.ndarray, staff_id: int) -> str:
        profile_dir = Path(settings.MEDIA_ROOT) / "recognition" / "profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        path = profile_dir / f"staff_{staff_id}.jpg"
        Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
                        ).save(path, format="JPEG", quality=90)
        return str(path.relative_to(settings.MEDIA_ROOT)).replace("\\", "/")


def get_face_engine() -> FaceEngine:
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                _engine = FaceEngine()
    return _engine
