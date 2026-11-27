"""Train ArcFace galleries from saved enrollment photos (ported from AIAttendance)."""
from __future__ import annotations

from pathlib import Path

from django.conf import settings

from recognition.services.face_engine import MODEL_VERSION, get_face_engine


class TrainingError(ValueError):
    pass


def min_enrollment_images() -> int:
    return max(3, int(getattr(settings, "ATTENDANCE_MIN_ENROLLMENT_IMAGES", 5)))


def train_enrollment(enrollment) -> dict:
    required = min_enrollment_images()
    if enrollment.total_images < required:
        raise TrainingError(
            f"Need at least {required} images, currently have {enrollment.total_images}"
        )

    engine = get_face_engine()
    folder = Path(settings.MEDIA_ROOT) / enrollment.dataset_folder
    # One training path (FaceEngine.train_enrollment): embeddings come from the ML node's GPU engine.
    result = engine.train_enrollment(enrollment, folder, required=required)
    if not result.get("trained"):
        raise TrainingError(result.get("error") or "Training failed")
    enrollment.refresh_from_db()
    return {
        "trained": True,
        "embedding_dim": result.get("embedding_dim"),
        "images_used": result.get("images_used"),
        "embeddings_stored": len(enrollment.embeddings or []),
        "model_version": MODEL_VERSION,
        "enrollment": enrollment,
    }
