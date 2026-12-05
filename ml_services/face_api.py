"""``POST /faces/analyze`` — every face in an image, measured once on the GPU.

The Django backend has no face model; enrollment, webcam / selfie attendance and visitor faces
send the photo here and apply their own rules (thresholds, review queue) to what comes back.
"""
from __future__ import annotations

from typing import Any

import numpy as np

from face_engine import (
    MODEL_TAG,
    apply_clahe_bgr,
    closest_face,
    correct_exposure,
    face_area,
    face_crop,
    face_embedding,
    face_quality,
    face_yaw_pitch,
    get_face_engine,
    lighting_variants,
    mean_brightness,
    yaw_bucket,
)

# A dim scene gets one CLAHE retry when nothing was found (bright empty frames would just double the cost).
DARK_FRAME_MEAN = 80.0
LIVENESS_SOURCES = ("webcam", "cctv")


def _raw_embedding_norm(face) -> float | None:
    raw = getattr(face, "embedding", None)
    if raw is None:
        return None
    try:
        return round(float(np.linalg.norm(np.asarray(raw, dtype=np.float32))), 3)
    except Exception:
        return None


def _face_dict(image: np.ndarray, face, *, liveness: str) -> dict[str, Any]:
    yaw, pitch = face_yaw_pitch(face)
    emb = face_embedding(face)
    out: dict[str, Any] = {
        "bbox": [round(float(v), 2) for v in face.bbox[:4]],
        "kps": [[round(float(x), 2), round(float(y), 2)] for x, y in np.asarray(face.kps).reshape(-1, 2)]
        if getattr(face, "kps", None) is not None
        else [],
        "det_score": round(float(face.det_score), 4),
        "embedding": [] if emb is None else [float(v) for v in emb],
        # Length of the RAW ArcFace vector (the "embedding" above is unit-length, always 1.0).
        # A covered / partly hidden face gives a clearly shorter raw vector.
        "embedding_norm": _raw_embedding_norm(face),
        "pose": {"yaw": round(yaw, 1), "pitch": round(pitch, 1), "bucket": yaw_bucket(yaw)},
        "quality": face_quality(image, face),
    }
    if liveness in LIVENESS_SOURCES:
        from antispoof import get_antispoof

        out["liveness"] = get_antispoof().evaluate(image, face.bbox, source=liveness)
    return out


def _relight(image: np.ndarray, face):
    """Badly exposed face: re-detect on an exposure-corrected copy, keeping the SAME person."""
    crop = face_crop(image, face.bbox)
    if crop.size == 0 or 50.0 <= mean_brightness(crop) <= 200.0:
        return image, face
    corrected = correct_exposure(image)
    match = closest_face(get_face_engine().detect(corrected), face.bbox)
    return (corrected, match) if match is not None else (image, face)


def _variant_embeddings(image: np.ndarray, face) -> list[list[float]]:
    """Embeddings of the same face on gamma / CLAHE copies of the photo (enrollment training)."""
    engine = get_face_engine()
    out: list[list[float]] = []
    for variant in lighting_variants(image):
        match = closest_face(engine.detect_crop(variant), face.bbox)
        emb = face_embedding(match) if match is not None else None
        if emb is not None:
            out.append([float(v) for v in emb])
    return out


def analyze_image(
    image: np.ndarray,
    *,
    max_faces: int = 0,
    detect_width: int = 0,
    det_size: int = 0,
    liveness: str = "off",
    enhance: bool = False,
    variants: bool = False,
) -> dict[str, Any]:
    """Faces sorted largest first. ``enhance``: CLAHE retry on dim frames + relight the largest face.
    ``variants``: also return ``variant_embeddings`` of the largest face under lighting variants."""
    engine = get_face_engine()
    work = image
    faces = engine.detect(work, det_size=det_size or None, detect_width=detect_width or None)
    if not faces and not detect_width:
        faces = engine.detect_crop(work)
    enhanced = ""
    if not faces and enhance and mean_brightness(work) < DARK_FRAME_MEAN:
        work = apply_clahe_bgr(image)
        faces = engine.detect(work, det_size=det_size or None, detect_width=detect_width or None)
        enhanced = "clahe" if faces else ""
    faces = sorted(faces, key=face_area, reverse=True)
    if max_faces and max_faces > 0:
        faces = faces[: int(max_faces)]
    results = []
    for index, face in enumerate(faces):
        img = work
        if enhance and index == 0:
            img, face = _relight(work, face)
            if img is not work:
                enhanced = enhanced or "exposure"
        results.append(_face_dict(img, face, liveness=liveness))
    liveness_available = None
    if liveness in LIVENESS_SOURCES:
        from antispoof import get_antispoof

        liveness_available = get_antispoof().available()
    variant_embeddings: list[list[float]] = []
    if variants and faces:
        variant_embeddings = _variant_embeddings(work, faces[0])
    height, width = image.shape[:2]
    return {
        "model": MODEL_TAG,
        "embedding_dim": engine.embedding_dim,
        "provider": engine.provider,
        "image_size": [int(width), int(height)],
        "enhanced": enhanced,
        "liveness_available": liveness_available,
        "faces": results,
        "variant_embeddings": variant_embeddings,
    }
