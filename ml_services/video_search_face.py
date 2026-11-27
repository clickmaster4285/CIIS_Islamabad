"""Face helpers for Find-in-Video, on the shared GPU face engine (``face_engine.py``).

Faces are returned in the row layout ``video_search.py`` expects —
``[x, y, w, h, 5 × (x, y) landmarks, score]`` (15 floats) — built from InsightFace detections.
The engine serialises GPU inference itself, so search jobs and live cameras can share it.
"""

from __future__ import annotations

import cv2
import numpy as np

from face_engine import face_area, face_embedding, get_face_engine


def _upscale_if_small(image: np.ndarray, min_side: int = 100) -> np.ndarray:
    h, w = image.shape[:2]
    if min(h, w) >= min_side:
        return image
    scale = min_side / min(h, w)
    return cv2.resize(image, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_LINEAR)


def _face_row(face) -> np.ndarray:
    """InsightFace Face → 15-float row (box as x, y, w, h; 5 landmarks; detector score)."""
    x1, y1, x2, y2 = [float(v) for v in face.bbox[:4]]
    row = np.zeros(15, dtype=np.float32)
    row[:4] = (x1, y1, max(x2 - x1, 1.0), max(y2 - y1, 1.0))
    kps = getattr(face, "kps", None)
    if kps is not None:
        row[4:14] = np.asarray(kps, dtype=np.float32).reshape(-1)[:10]
    row[14] = float(getattr(face, "det_score", 0.0))
    return row


def _scale_face_to_original(face, scale: float):
    """Face row from the upscaled image → original pixels (index 14 is the score)."""
    out = np.array(face, dtype=np.float32, copy=True)
    if scale and abs(scale - 1.0) > 1e-6:
        out[:14] = out[:14] / float(scale)
    return out


def _largest(image: np.ndarray):
    faces = get_face_engine().detect_crop(image)
    return max(faces, key=face_area) if faces else None


def largest_face(image: np.ndarray):
    """Largest face in ``image`` with coordinates in ``image``'s own (original) pixels."""
    if image is None or image.size == 0:
        return None
    work = _upscale_if_small(image)
    scale = work.shape[0] / float(max(image.shape[0], 1))
    face = _largest(work)
    return None if face is None else _scale_face_to_original(_face_row(face), scale)


def face_crop(image: np.ndarray, face) -> np.ndarray | None:
    if image is None or image.size == 0 or face is None:
        return None
    h, w = image.shape[:2]
    fw, fh = max(float(face[2]), 1.0), max(float(face[3]), 1.0)
    x, y = int(face[0]), int(face[1])
    x2, y2 = min(w, x + int(fw)), min(h, y + int(fh))
    crop = image[max(0, y):y2, max(0, x):x2]
    return crop if crop.size else None


def extract_embedding(image: np.ndarray) -> list[float]:
    """ArcFace embedding (unit length) for the largest face, or [] if none."""
    if image is None or image.size == 0:
        return []
    try:
        face = _largest(_upscale_if_small(image))
        if face is None:
            return []
        feature = face_embedding(face)
        return [] if feature is None else [float(v) for v in feature]
    except Exception as exc:
        print(f"[video-search-face] extract_embedding failed: {exc}")
        return []
