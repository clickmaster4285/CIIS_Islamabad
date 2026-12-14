"""
Match detected faces against embedding vectors loaded from the Django database.

Detection + embedding come from the single GPU face engine (``face_engine.py``: InsightFace
SCRFD + ArcFace). This module only decides *who* a face is.

Steps implemented:
  4 — Skip low-quality enrollment embeddings during matching
  5 — Optional FAISS index for large galleries (cosine verification on top-K)
  6 — Threshold via ML_FACE_THRESHOLD (use face_calibration.suggest_threshold for tuning)
  7 — TrackRecognitionCache: recognize once per track, occasional re-verification
  8 — UnknownFaceCache: stable temporary IDs for repeated unknown faces

Vectors of another model or size (e.g. old 128-d SFace rows) are never compared with ArcFace
vectors; they are skipped until ``manage.py reembed_faces`` replaces them.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field

import numpy as np

from face_engine import (
    MODEL_TAG,
    face_area,
    face_crop,
    face_embedding,
    face_yaw_pitch,
    get_face_engine,
    laplacian_blur,
    mean_brightness,
)
from live_metrics import get_live_metrics

# ArcFace cosine. Same person on clear CCTV is typically 0.55-0.75; two DIFFERENT people on
# small/blurry CCTV faces often score 0.35-0.45 — a 0.32-0.40 pass mark marked strangers as staff.
DEFAULT_MATCH_THRESHOLD = float(os.getenv("ML_FACE_THRESHOLD", "0.50"))
# The winner must beat the best score of any OTHER enrolled person by this much, otherwise the
# face is "unknown" (with a tiny gallery a stranger's nearest staff member always "wins").
MATCH_MARGIN = max(0.0, float(os.getenv("ML_FACE_MATCH_MARGIN", "0.08")))

# Live face quality gate — applied after detection, before matching.
FACE_MIN_CONFIDENCE = float(os.getenv("ML_FACE_MIN_CONFIDENCE", "0.50"))
FACE_MIN_SIZE_PX = int(os.getenv("ML_FACE_MIN_SIZE", "100"))
FACE_MIN_LAPLACIAN_VAR = float(os.getenv("ML_FACE_MIN_LAPLACIAN_VAR", "50"))
FACE_MIN_BRIGHTNESS = float(os.getenv("ML_FACE_MIN_BRIGHTNESS", "35"))
FACE_MAX_BRIGHTNESS = float(os.getenv("ML_FACE_MAX_BRIGHTNESS", "225"))
FACE_MAX_YAW_DEG = float(os.getenv("ML_FACE_MAX_YAW_DEG", "45"))
FACE_MAX_PITCH_DEG = float(os.getenv("ML_FACE_MAX_PITCH_DEG", "40"))

# Step 4 — ignore poor enrollment vectors when matching.
ENROLLMENT_MIN_QUALITY = float(os.getenv("ML_FACE_ENROLLMENT_MIN_QUALITY", "0.55"))

# Relaxed quality gates for staff photo enrollment (supports pose variations).
ENROLL_MIN_CONFIDENCE = float(os.getenv("ML_FACE_ENROLL_MIN_CONFIDENCE", "0.40"))
ENROLL_MIN_SIZE_PX = int(os.getenv("ML_FACE_ENROLL_MIN_SIZE", "60"))
ENROLL_MIN_LAPLACIAN_VAR = float(os.getenv("ML_FACE_ENROLL_MIN_LAPLACIAN_VAR", "25"))
ENROLL_MIN_BRIGHTNESS = float(os.getenv("ML_FACE_ENROLL_MIN_BRIGHTNESS", "25"))
ENROLL_MAX_BRIGHTNESS = float(os.getenv("ML_FACE_ENROLL_MAX_BRIGHTNESS", "235"))
ENROLL_MAX_YAW_DEG = float(os.getenv("ML_FACE_ENROLL_MAX_YAW_DEG", "60"))
ENROLL_MAX_PITCH_DEG = float(os.getenv("ML_FACE_ENROLL_MAX_PITCH_DEG", "55"))
ENROLL_UPSCALE_MIN_SIDE = int(os.getenv("ML_FACE_ENROLL_UPSCALE_MIN_SIDE", "120"))
# Enroll the most confident face even when no face passed the enrollment gates (off by default).
ENROLL_ALLOW_FALLBACK = os.getenv("ML_FACE_ENROLL_ALLOW_FALLBACK", "0").strip().lower() in ("1", "true", "yes")

# Step 5 — FAISS activates when enrolled vector count reaches this (0 = disabled).
FAISS_MIN_EMBEDDINGS = int(os.getenv("ML_FACE_FAISS_MIN_EMBEDDINGS", "500"))
FAISS_TOP_K = max(1, int(os.getenv("ML_FACE_FAISS_TOP_K", "5")))

# Step 7 — re-run face match on an active track after this many seconds.
TRACK_REVERIFY_SEC = float(os.getenv("ML_FACE_TRACK_REVERIFY_SEC", "30"))

# Step 8 — unknown gallery matching.
UNKNOWN_MATCH_THRESHOLD = float(os.getenv("ML_FACE_UNKNOWN_MATCH_THRESHOLD", "0.45"))
UNKNOWN_TTL_SEC = float(os.getenv("ML_FACE_UNKNOWN_TTL_SEC", "600"))
UNKNOWN_MAX_ENTRIES = max(10, int(os.getenv("ML_FACE_UNKNOWN_MAX_ENTRIES", "500")))

try:
    import faiss as _faiss

    _FAISS_AVAILABLE = True
except ImportError:
    _faiss = None
    _FAISS_AVAILABLE = False


def _unit(vector) -> np.ndarray:
    vec = np.asarray(vector, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 0 else vec


def cosine(a, b) -> float:
    """Cosine similarity of two vectors; -1.0 when their sizes differ (different models)."""
    va, vb = np.asarray(a, dtype=np.float32).reshape(-1), np.asarray(b, dtype=np.float32).reshape(-1)
    if va.size == 0 or va.size != vb.size:
        return -1.0
    na, nb = float(np.linalg.norm(va)), float(np.linalg.norm(vb))
    if na <= 0 or nb <= 0:
        return -1.0
    return float(np.dot(va, vb) / (na * nb))


def _pick_identity(scored, *, threshold: float, margin: float) -> tuple[str, float]:
    """Best identity from ``(identity, score)`` pairs (several vectors per identity allowed).

    Returns ``("unknown", threshold)`` when the best score is below ``threshold`` and
    ``("unknown", best)`` when the best identity does not lead the runner-up IDENTITY by
    ``margin``; otherwise ``(identity, best)``.
    """
    per_identity: dict[str, float] = {}
    for identity, score in scored:
        if score > per_identity.get(identity, -2.0):
            per_identity[identity] = float(score)
    if not per_identity:
        return "unknown", float(threshold)
    ranked = sorted(per_identity.items(), key=lambda kv: kv[1], reverse=True)
    best_name, best_score = ranked[0]
    if best_score < float(threshold):
        return "unknown", float(threshold)
    runner_up = ranked[1][1] if len(ranked) > 1 else -1.0
    if margin > 0 and best_score - runner_up < margin:
        return "unknown", best_score
    return best_name, best_score


def _normalize_rows(matrix: np.ndarray) -> np.ndarray:
    out = np.asarray(matrix, dtype=np.float32)
    if out.ndim == 1:
        out = out.reshape(1, -1)
    norms = np.linalg.norm(out, axis=1, keepdims=True)
    norms[norms <= 0] = 1.0
    return out / norms


def _frame_face_bbox(face_bbox, origin_x: int, origin_y: int, width: int, height: int) -> list[int] | None:
    """Crop-local face box → pixels of the full camera frame."""
    if not face_bbox or len(face_bbox) < 4:
        return None
    x1 = max(0, min(width - 1, int(round(float(face_bbox[0]) + origin_x))))
    y1 = max(0, min(height - 1, int(round(float(face_bbox[1]) + origin_y))))
    x2 = max(0, min(width, int(round(float(face_bbox[2]) + origin_x))))
    y2 = max(0, min(height, int(round(float(face_bbox[3]) + origin_y))))
    if x2 <= x1 or y2 <= y1:
        return None
    return [x1, y1, x2, y2]


def is_unknown_label(label: str) -> bool:
    value = (label or "").strip().lower()
    return not value or value in {"unknown", "person", "face"} or value.startswith("unknown:")


@dataclass
class EnrolledFace:
    identity: str
    feature: np.ndarray
    quality: float | None = None

    def active_for_matching(self, min_quality: float) -> bool:
        if self.quality is None:
            return True
        return float(self.quality) >= min_quality


@dataclass
class RecognitionResult:
    identity: str
    score: float
    embedding: list[float] = field(default_factory=list)
    is_known: bool = False
    is_unknown_temp: bool = False
    match_method: str = "linear"
    # Face box in the crop that was recognised, pixels [x1, y1, x2, y2]. Set whenever a face
    # was found, including when the quality gate then refused the face for matching.
    face_bbox: list[float] = field(default_factory=list)
    face_det_score: float = 0.0


class UnknownFaceCache:
    """Step 8 — reuse the same temporary ID when the same unknown face reappears."""

    def __init__(
        self,
        *,
        match_threshold: float = UNKNOWN_MATCH_THRESHOLD,
        ttl_sec: float = UNKNOWN_TTL_SEC,
        max_entries: int = UNKNOWN_MAX_ENTRIES,
    ):
        self.match_threshold = match_threshold
        self.ttl_sec = ttl_sec
        self.max_entries = max_entries
        self._entries: list[tuple[str, np.ndarray, float]] = []
        self._counter = 0
        self._lock = threading.Lock()

    def resolve(self, feature: np.ndarray) -> tuple[str, float]:
        now = time.time()
        feature = _unit(feature)
        with self._lock:
            self._prune(now)
            best_id = ""
            best_score = float(self.match_threshold)
            for temp_id, stored, _last_seen in self._entries:
                score = cosine(feature, stored)
                if score > best_score:
                    best_score = score
                    best_id = temp_id
            if best_id:
                self._touch(best_id, now)
                return best_id, best_score

            self._counter += 1
            temp_id = f"unknown:U{self._counter:04d}"
            self._entries.append((temp_id, feature.copy(), now))
            if len(self._entries) > self.max_entries:
                self._entries.sort(key=lambda item: item[2])
                self._entries = self._entries[-self.max_entries :]
            return temp_id, 0.0

    def _touch(self, temp_id: str, now: float) -> None:
        for idx, (entry_id, feature, _last_seen) in enumerate(self._entries):
            if entry_id == temp_id:
                self._entries[idx] = (entry_id, feature, now)
                break

    def _prune(self, now: float) -> None:
        if self.ttl_sec <= 0:
            return
        cutoff = now - self.ttl_sec
        self._entries = [(tid, feat, seen) for tid, feat, seen in self._entries if seen >= cutoff]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._entries)


class TrackRecognitionCache:
    """Step 7 — recognize once per track; re-verify occasionally."""

    def __init__(self, *, reverify_sec: float = TRACK_REVERIFY_SEC):
        self.reverify_sec = reverify_sec
        self._tracks: dict[tuple[str, int], dict] = {}
        self._lock = threading.Lock()

    def get(self, camera_key: str, track_id: int, *, now: float | None = None) -> dict | None:
        now = time.time() if now is None else now
        with self._lock:
            state = self._tracks.get((camera_key, int(track_id)))
            if not state:
                return None
            if now - float(state.get("recognized_at", 0)) >= self.reverify_sec:
                return None
            return dict(state)

    def put(
        self,
        camera_key: str,
        track_id: int,
        *,
        identity: str,
        score: float,
        embedding: list[float],
        now: float | None = None,
    ) -> None:
        now = time.time() if now is None else now
        with self._lock:
            self._tracks[(camera_key, int(track_id))] = {
                "identity": identity,
                "score": float(score),
                "embedding": list(embedding),
                "recognized_at": now,
            }

    def drop(self, camera_key: str, track_id: int) -> None:
        with self._lock:
            self._tracks.pop((camera_key, int(track_id)), None)

    def prune_inactive(self, camera_key: str, active_track_ids: set[int]) -> None:
        with self._lock:
            stale = [key for key in self._tracks if key[0] == camera_key and key[1] not in active_track_ids]
            for key in stale:
                self._tracks.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._tracks.clear()


class _FaissGallery:
    """Step 5 — approximate nearest-neighbour search with exact cosine verification."""

    def __init__(self):
        self._index = None
        self._identities: list[str] = []
        self._features: list[np.ndarray] = []
        # Most vectors any single identity has; sizes the search so the runner-up is exact.
        self._max_per_identity = 0

    @property
    def ready(self) -> bool:
        return self._index is not None and len(self._identities) > 0

    def rebuild(self, enrolled: list[EnrolledFace], *, min_quality: float, dim: int) -> bool:
        self._index = None
        self._identities = []
        self._features = []
        self._max_per_identity = 0
        if not _FAISS_AVAILABLE or _faiss is None:
            return False
        active = [r for r in enrolled if r.active_for_matching(min_quality) and r.feature.size == dim]
        if not active:
            return False
        matrix = _normalize_rows(np.vstack([row.feature.reshape(-1) for row in active]))
        index = _faiss.IndexFlatIP(dim)
        index.add(matrix)
        self._index = index
        self._identities = [row.identity for row in active]
        self._features = [row.feature for row in active]
        per_identity: dict[str, int] = {}
        for identity in self._identities:
            per_identity[identity] = per_identity.get(identity, 0) + 1
        self._max_per_identity = max(per_identity.values())
        return True

    def search(
        self, feature: np.ndarray, *, top_k: int, threshold: float, margin: float = 0.0
    ) -> tuple[str, float]:
        if not self.ready:
            return "unknown", float(threshold)
        query = _normalize_rows(np.asarray(feature, dtype=np.float32).reshape(1, -1))
        if query.shape[1] != self._index.d:
            return "unknown", float(threshold)
        # The leader owns at most _max_per_identity vectors, so the nearest
        # (_max_per_identity + 1) always include the best vector of the runner-up IDENTITY:
        # the clear-winner margin is exact for any gallery size (600+ staff × N photos).
        k = min(max(max(1, top_k), self._max_per_identity + 1), len(self._identities))
        _scores, indices = self._index.search(query, k)
        scored = [
            (self._identities[int(idx)], cosine(feature, self._features[int(idx)]))
            for idx in indices[0]
            if idx >= 0
        ]
        return _pick_identity(scored, threshold=threshold, margin=margin)


def _dominant_dim(rows: list[EnrolledFace]) -> int:
    counts: dict[int, int] = {}
    for row in rows:
        counts[row.feature.size] = counts.get(row.feature.size, 0) + 1
    return max(counts, key=counts.get) if counts else 0


class KnownFaceDB:
    """In-memory face matcher. Vectors are loaded from the database via apply_db_embeddings()."""

    def __init__(self, threshold: float = DEFAULT_MATCH_THRESHOLD):
        self.threshold = float(threshold)
        self.known: list[EnrolledFace] = []
        self.enrollment_min_quality = ENROLLMENT_MIN_QUALITY
        self.faiss_min_embeddings = FAISS_MIN_EMBEDDINGS
        self.faiss_top_k = FAISS_TOP_K
        self.match_margin = MATCH_MARGIN
        # Fails (FaceEngineGpuError) when there is no GPU — the API server refuses to start.
        self.engine = get_face_engine()
        self.model = MODEL_TAG
        self.embedding_dim = int(getattr(self.engine, "embedding_dim", 512))
        self._lock = threading.Lock()
        # Serialises gallery rebuilds (reload + apply) so two reloads cannot interleave.
        self._build_lock = threading.Lock()
        self._replace_pending = False
        self._faiss = _FaissGallery()
        self.unknown_cache = UnknownFaceCache()
        self.track_cache = TrackRecognitionCache()

    # ---- gallery -----------------------------------------------------------------------------

    def reload(self):
        """Mark the gallery for replacement by the next ``apply_db_embeddings()`` call.

        The old gallery keeps serving matches until the new one is fully built, so live
        recognition never sees an empty (or half-built) gallery during a database reload.
        """
        with self._lock:
            self._replace_pending = True

    def clear_gallery(self) -> None:
        """Drop every enrolled vector right now (atomic swap to an empty gallery)."""
        self._swap_gallery([], _FaissGallery())

    def _build_index(self, known: list[EnrolledFace]) -> _FaissGallery:
        gallery = _FaissGallery()
        if self.faiss_min_embeddings <= 0:
            return gallery
        dim = getattr(self, "embedding_dim", 0) or _dominant_dim(known)
        active_count = sum(
            1 for row in known if row.active_for_matching(self.enrollment_min_quality) and row.feature.size == dim
        )
        if active_count < self.faiss_min_embeddings:
            return gallery
        if gallery.rebuild(known, min_quality=self.enrollment_min_quality, dim=dim):
            print(f"[face] FAISS index ready ({active_count} enrollment vectors, top_k={self.faiss_top_k})")
        return gallery

    def _swap_gallery(self, known: list[EnrolledFace], faiss_gallery: _FaissGallery) -> None:
        """Install a fully built gallery under the match lock; cached track identities are stale."""
        with self._lock:
            self.known = known
            self._faiss = faiss_gallery
            self._replace_pending = False
        self.track_cache.clear()

    @staticmethod
    def embedding_to_list(feature: np.ndarray) -> list[float]:
        return [float(v) for v in np.asarray(feature, dtype=np.float32).reshape(-1)]

    def _make_enrolled(self, identity: str, embedding, quality: float | None = None) -> EnrolledFace | None:
        identity = (identity or "").strip()
        if not identity:
            return None
        feature = _unit(embedding)
        if feature.size == 0:
            return None
        dim = getattr(self, "embedding_dim", 0)
        if dim and feature.size != dim:
            # A vector from another model (old SFace 128-d) can never match ArcFace.
            return None
        return EnrolledFace(identity=identity, feature=feature, quality=float(quality) if quality is not None else None)

    def register_embedding(self, identity: str, embedding, *, quality: float | None = None) -> None:
        """Add one vector (copy-on-write; the FAISS index is rebuilt by apply_db_embeddings)."""
        row = self._make_enrolled(identity, embedding, quality)
        if row is None:
            return
        with self._lock:
            self.known = [*self.known, row]

    def _rows_from_entries(self, entries: list[dict] | None) -> list[EnrolledFace]:
        rows: list[EnrolledFace] = []
        skipped = 0
        for entry in entries or []:
            identity = str(entry.get("identity") or "").strip()
            embedding = entry.get("embedding")
            if not identity or not isinstance(embedding, list) or not embedding:
                continue
            quality_raw = entry.get("quality")
            row = self._make_enrolled(identity, embedding, float(quality_raw) if quality_raw is not None else None)
            if row is None:
                skipped += 1
                continue
            rows.append(row)
        if skipped:
            print(
                f"[face] skipped {skipped} gallery vector(s) of another model/size "
                f"(expected {getattr(self, 'embedding_dim', '?')}-d {getattr(self, 'model', MODEL_TAG)}); "
                "run `manage.py reembed_faces` on the backend"
            )
        return rows

    def replace_embeddings(self, entries: list[dict]) -> int:
        """Build a brand-new gallery + FAISS index off to the side, then swap it in atomically."""
        rows = self._rows_from_entries(entries)
        with self._build_lock:
            self._swap_gallery(rows, self._build_index(rows))
        return len(rows)

    def apply_db_embeddings(self, entries: list[dict]) -> int:
        """Add DB vectors. After ``reload()`` this replaces the whole gallery in one atomic swap."""
        rows = self._rows_from_entries(entries)
        with self._build_lock:
            with self._lock:
                base = [] if self._replace_pending else list(self.known)
            known = base + rows
            self._swap_gallery(known, self._build_index(known))
        return len(rows)

    def matching_stats(self) -> dict:
        active = [row for row in self.known if row.active_for_matching(self.enrollment_min_quality)]
        return {
            "model": getattr(self, "model", MODEL_TAG),
            "embedding_dim": getattr(self, "embedding_dim", 0),
            "enrolled_vectors": len(self.known),
            "active_vectors": len(active),
            "unique_identities": len({row.identity for row in active}),
            "enrollment_min_quality": self.enrollment_min_quality,
            "threshold": self.threshold,
            "match_margin": getattr(self, "match_margin", MATCH_MARGIN),
            "faiss_available": _FAISS_AVAILABLE,
            "faiss_enabled": self._faiss.ready,
            "faiss_min_embeddings": self.faiss_min_embeddings,
            "faiss_top_k": self.faiss_top_k,
            "unknown_cache_size": self.unknown_cache.size,
            "track_cache_size": len(self.track_cache._tracks),
        }

    # ---- detection + quality ------------------------------------------------------------------

    @staticmethod
    def _clamp_bbox(bbox, width, height, pad_ratio=0.0):
        x1, y1, x2, y2 = [float(v) for v in bbox[:4]]
        bw, bh = x2 - x1, y2 - y1
        if pad_ratio > 0:
            x1, y1, x2, y2 = x1 - bw * pad_ratio, y1 - bh * pad_ratio, x2 + bw * pad_ratio, y2 + bh * pad_ratio
        x1 = max(0, min(width - 1, int(x1)))
        y1 = max(0, min(height - 1, int(y1)))
        x2 = max(0, min(width, int(x2)))
        y2 = max(0, min(height, int(y2)))
        return x1, y1, x2, y2

    @staticmethod
    def _upscale_if_small(image: np.ndarray, min_side=100):
        import cv2

        h, w = image.shape[:2]
        if min(h, w) >= min_side:
            return image
        scale = min_side / min(h, w)
        return cv2.resize(image, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_LINEAR)

    def _faces_by_area(self, image: np.ndarray) -> list:
        faces = self.engine.detect_crop(image)
        return sorted(faces, key=face_area, reverse=True)

    def largest_face(self, image: np.ndarray):
        """Largest detected InsightFace Face (or None)."""
        if image is None or image.size == 0:
            return None
        faces = self._faces_by_area(image)
        return faces[0] if faces else None

    def locate_largest_face(self, image: np.ndarray):
        """Largest face on ``image``.

        Returns ``(face, work, bbox, det_score)`` where ``work`` is the (possibly upscaled)
        image the detector ran on and ``bbox`` is in the original ``image`` pixels.
        ``None`` when no face is found.
        """
        if image is None or getattr(image, "size", 0) == 0:
            return None
        orig_h = max(int(image.shape[0]), 1)
        orig_w = max(int(image.shape[1]), 1)
        work = self._upscale_if_small(image)
        face = self.largest_face(work)
        if face is None:
            return None
        sx = orig_w / float(max(int(work.shape[1]), 1))
        sy = orig_h / float(max(int(work.shape[0]), 1))
        x1, y1, x2, y2 = [float(v) for v in face.bbox[:4]]
        bbox = [x1 * sx, y1 * sy, x2 * sx, y2 * sy]
        return face, work, bbox, float(getattr(face, "det_score", 0.0) or 0.0)

    def face_crop(self, image: np.ndarray, face) -> np.ndarray | None:
        if image is None or image.size == 0 or face is None:
            return None
        crop = face_crop(image, face.bbox)
        return crop if crop is not None and crop.size else None

    @staticmethod
    def _face_quality_metrics(image: np.ndarray, face, *, max_yaw: float, max_pitch: float) -> dict[str, float]:
        h, w = image.shape[:2]
        confidence = float(getattr(face, "det_score", 0.0))
        x1, y1, x2, y2 = [float(v) for v in face.bbox[:4]]
        fw, fh = max(x2 - x1, 1.0), max(y2 - y1, 1.0)
        size_score = min(1.0, max(0.0, ((fw * fh) / max(w * h, 1) - 0.01) / 0.25))
        crop = face_crop(image, face.bbox)
        lap_var = laplacian_blur(crop)
        brightness = mean_brightness(crop)
        yaw, pitch = face_yaw_pitch(face)
        pose_score = max(0.0, 1.0 - (abs(yaw) / max(max_yaw, 1e-6) + abs(pitch) / max(max_pitch, 1e-6)) * 0.5)
        brightness_score = 1.0
        if brightness < FACE_MIN_BRIGHTNESS:
            brightness_score = max(0.0, brightness / max(FACE_MIN_BRIGHTNESS, 1.0))
        elif brightness > FACE_MAX_BRIGHTNESS:
            brightness_score = max(0.0, 1.0 - (brightness - FACE_MAX_BRIGHTNESS) / max(255.0 - FACE_MAX_BRIGHTNESS, 1.0))
        quality = 0.35 * confidence + 0.20 * size_score + 0.20 * min(1.0, lap_var / 500.0) + 0.15 * pose_score + 0.10 * brightness_score
        return {
            "confidence": confidence,
            "width": fw,
            "height": fh,
            "laplacian_var": lap_var,
            "brightness": brightness,
            "yaw": yaw,
            "pitch": pitch,
            "quality": round(float(max(0.0, min(1.0, quality))), 4),
        }

    def _passes_face_quality(self, image: np.ndarray, face, *, upscale: float = 1.0) -> tuple[bool, dict[str, float]]:
        """Live quality gate. ``upscale`` = factor ``image`` was enlarged by before detection;
        the minimum-size gate is applied to the face's size in the ORIGINAL camera pixels."""
        m = self._face_quality_metrics(image, face, max_yaw=FACE_MAX_YAW_DEG, max_pitch=FACE_MAX_PITCH_DEG)
        scale = max(float(upscale or 1.0), 1e-6)
        m["orig_width"], m["orig_height"] = m["width"] / scale, m["height"] / scale
        ok = (
            m["confidence"] >= FACE_MIN_CONFIDENCE
            and m["orig_width"] >= FACE_MIN_SIZE_PX
            and m["orig_height"] >= FACE_MIN_SIZE_PX
            and m["laplacian_var"] >= FACE_MIN_LAPLACIAN_VAR
            and FACE_MIN_BRIGHTNESS <= m["brightness"] <= FACE_MAX_BRIGHTNESS
            and abs(m["yaw"]) <= FACE_MAX_YAW_DEG
            and abs(m["pitch"]) <= FACE_MAX_PITCH_DEG
        )
        return ok, m

    def _passes_enrollment_quality(self, image: np.ndarray, face) -> tuple[bool, dict[str, float]]:
        """Relaxed gates for uploaded enrollment photos (left/right/up/down poses)."""
        m = self._face_quality_metrics(image, face, max_yaw=ENROLL_MAX_YAW_DEG, max_pitch=ENROLL_MAX_PITCH_DEG)
        ok = (
            m["confidence"] >= ENROLL_MIN_CONFIDENCE
            and m["width"] >= ENROLL_MIN_SIZE_PX
            and m["height"] >= ENROLL_MIN_SIZE_PX
            and m["laplacian_var"] >= ENROLL_MIN_LAPLACIAN_VAR
            and ENROLL_MIN_BRIGHTNESS <= m["brightness"] <= ENROLL_MAX_BRIGHTNESS
            and abs(m["yaw"]) <= ENROLL_MAX_YAW_DEG
            and abs(m["pitch"]) <= ENROLL_MAX_PITCH_DEG
        )
        return ok, m

    def _extract_enrollment_feature_with_meta(self, image: np.ndarray, *, allow_fallback: bool | None = None) -> dict | None:
        """Pick the best-quality face that passes the enrollment gates.

        When none passes the result is ``None`` unless ``allow_fallback`` (default env
        ML_FACE_ENROLL_ALLOW_FALLBACK, off) — then the most confident face is returned with
        ``passed=False`` so the caller can decide whether a poor photo may still be enrolled.
        """
        if allow_fallback is None:
            allow_fallback = ENROLL_ALLOW_FALLBACK
        image = self._upscale_if_small(image, min_side=ENROLL_UPSCALE_MIN_SIDE)
        best = None
        fallback = None
        for face in self._faces_by_area(image):
            passed, metrics = self._passes_enrollment_quality(image, face)
            if passed:
                if best is None or metrics["quality"] > best[0]:
                    best = (metrics["quality"], face, metrics)
                continue
            if metrics["confidence"] >= ENROLL_MIN_CONFIDENCE and fallback is None:
                fallback = (metrics["confidence"], face, metrics)
        passed = best is not None
        chosen = best if passed else (fallback if allow_fallback else None)
        if chosen is None:
            return None
        _, face, metrics = chosen
        feature = face_embedding(face)
        if feature is None:
            return None
        return {"feature": feature, "quality": metrics["quality"], "passed": passed}

    def _extract_feature_with_meta(self, image: np.ndarray) -> dict | None:
        m = get_live_metrics()
        t0 = time.perf_counter()
        orig_h = max(int(image.shape[0]), 1)
        image = self._upscale_if_small(image)
        upscale = image.shape[0] / float(orig_h)
        face = self.largest_face(image)
        t1 = time.perf_counter()
        m.record_stage("face.detect_embed", t1 - t0)
        if face is None:
            return None
        passed, metrics = self._passes_face_quality(image, face, upscale=upscale)
        m.record_stage("face.quality_check", time.perf_counter() - t1)
        if not passed:
            return None
        feature = face_embedding(face)
        if feature is None:
            return None
        return {"feature": feature, "quality": metrics["quality"]}

    def extract_embedding(self, image: np.ndarray, *, allow_fallback: bool | None = None) -> np.ndarray | None:
        """Face vector for enrollment (ArcFace, unit length)."""
        detail = self.extract_embedding_detail(image, allow_fallback=allow_fallback)
        return None if detail is None else detail["feature"]

    def extract_embedding_detail(self, image: np.ndarray, *, allow_fallback: bool | None = None) -> dict | None:
        """ArcFace vector plus enrollment quality metadata (``None`` when no face passed)."""
        if image is None or image.size == 0:
            return None
        return self._extract_enrollment_feature_with_meta(image, allow_fallback=allow_fallback)

    def _extract_feature(self, image: np.ndarray):
        detail = self._extract_feature_with_meta(image)
        return None if detail is None else detail["feature"]

    # ---- matching ------------------------------------------------------------------------------

    def _linear_gallery(self, dim: int):
        """(unit matrix, identity codes, identity names) of active vectors of size ``dim``.

        Rebuilt only when the gallery list is swapped (every change replaces ``self.known``),
        so a 600+ staff gallery costs one matrix product per face, not one Python loop step
        per enrolled photo. Caller holds ``self._lock``.
        """
        key = (id(self.known), len(self.known), float(self.enrollment_min_quality), int(dim))
        cached = getattr(self, "_linear_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        names: list[str] = []
        codes: list[int] = []
        vectors: list[np.ndarray] = []
        index: dict[str, int] = {}
        for row in self.known:
            if row.feature.size != dim or not row.active_for_matching(self.enrollment_min_quality):
                continue
            code = index.get(row.identity)
            if code is None:
                code = index[row.identity] = len(names)
                names.append(row.identity)
            codes.append(code)
            vectors.append(row.feature.reshape(-1))
        if vectors:
            built = (_normalize_rows(np.vstack(vectors)), np.asarray(codes, dtype=np.int64), names)
        else:
            built = (np.zeros((0, dim), dtype=np.float32), np.zeros(0, dtype=np.int64), [])
        self._linear_cache = (key, built)
        return built

    def _match_feature_linear(self, feature: np.ndarray) -> tuple[str, float]:
        margin = getattr(self, "match_margin", MATCH_MARGIN)
        query = np.asarray(feature, dtype=np.float32).reshape(-1)
        if query.size == 0 or float(np.linalg.norm(query)) <= 0:
            return "unknown", float(self.threshold)
        matrix, codes, names = self._linear_gallery(query.size)
        if not names:
            return "unknown", float(self.threshold)
        scores = matrix @ (query / float(np.linalg.norm(query)))
        best = np.full(len(names), -2.0, dtype=np.float32)
        np.maximum.at(best, codes, scores)  # best score per identity
        return _pick_identity(
            zip(names, (float(v) for v in best)), threshold=self.threshold, margin=margin
        )

    def _match_feature(self, feature: np.ndarray) -> tuple[str, float, str]:
        with self._lock:
            if self._faiss.ready:
                name, score = self._faiss.search(
                    feature,
                    top_k=self.faiss_top_k,
                    threshold=self.threshold,
                    margin=getattr(self, "match_margin", MATCH_MARGIN),
                )
                return name, score, "faiss"
            name, score = self._match_feature_linear(feature)
        return name, score, "linear"

    def recognize_feature(self, feature: np.ndarray, *, use_unknown_cache: bool = True) -> RecognitionResult:
        if feature is None:
            return RecognitionResult(identity="unknown", score=0.0)
        embedding = self.embedding_to_list(feature)
        if not self.known:
            if use_unknown_cache:
                temp_id, score = self.unknown_cache.resolve(feature)
                return RecognitionResult(
                    identity=temp_id, score=score, embedding=embedding, is_unknown_temp=True, match_method="unknown_cache"
                )
            return RecognitionResult(identity="unknown", score=0.0, embedding=embedding)

        name, score, method = self._match_feature(feature)
        if name != "unknown":
            return RecognitionResult(identity=name, score=score, embedding=embedding, is_known=True, match_method=method)
        if use_unknown_cache:
            temp_id, unknown_score = self.unknown_cache.resolve(feature)
            return RecognitionResult(
                identity=temp_id, score=unknown_score, embedding=embedding, is_unknown_temp=True, match_method="unknown_cache"
            )
        return RecognitionResult(identity="unknown", score=score, embedding=embedding, match_method=method)

    def recognize_with_score(self, image: np.ndarray) -> tuple[str, float]:
        result = self.recognize_with_detail(image)
        return result.identity, result.score

    def recognize_with_detail(self, image: np.ndarray, *, use_unknown_cache: bool = True) -> RecognitionResult:
        """Recognise the largest usable face. No face passed the gates → empty ``embedding``.

        The face box is kept even when the quality gate refuses the face, so the live
        overlay can still draw it.
        """
        if image is None or image.size == 0:
            return RecognitionResult(identity="unknown", score=0.0)
        t0 = time.perf_counter()
        try:
            located = self.locate_largest_face(image)
            if located is None:
                return RecognitionResult(identity="unknown", score=0.0)
            face, work, face_bbox, det_score = located
            upscale = work.shape[0] / float(max(int(image.shape[0]), 1))
            passed, _metrics = self._passes_face_quality(work, face, upscale=upscale)
            if not passed:
                return RecognitionResult(
                    identity="unknown",
                    score=0.0,
                    face_bbox=face_bbox,
                    face_det_score=det_score,
                )
            feature = face_embedding(face)
            if feature is None:
                return RecognitionResult(
                    identity="unknown",
                    score=0.0,
                    face_bbox=face_bbox,
                    face_det_score=det_score,
                )
            result = self.recognize_feature(feature, use_unknown_cache=use_unknown_cache)
            result.face_bbox = face_bbox
            result.face_det_score = det_score
            return result
        finally:
            get_live_metrics().record_model("face_recognize", latency=time.perf_counter() - t0, lock_wait=0.0, kind="gpu")

    def recognize_track(
        self,
        image: np.ndarray,
        *,
        camera_key: str,
        track_id: int,
        bbox=None,
        force: bool = False,
    ) -> RecognitionResult:
        """Step 7 — cache identity per ByteTrack id until re-verification is due."""
        if image is None or image.size == 0:
            return RecognitionResult(identity="unknown", score=0.0)
        if not force:
            cached = self.track_cache.get(camera_key, track_id)
            if cached:
                identity = str(cached["identity"])
                return RecognitionResult(
                    identity=identity,
                    score=float(cached.get("score") or 0.0),
                    embedding=list(cached.get("embedding") or []),
                    is_known=not is_unknown_label(identity),
                    is_unknown_temp=identity.startswith("unknown:"),
                    match_method="track_cache",
                )
        feature = self._extract_feature(image)
        if feature is None and bbox is not None:
            h, w = image.shape[:2]
            x1, y1, x2, y2 = self._clamp_bbox(bbox, w, h)
            if x2 > x1 and y2 > y1:
                feature = self._extract_feature(image[y1:y2, x1:x2])
        if feature is None:
            return RecognitionResult(identity="unknown", score=0.0)
        result = self.recognize_feature(feature)
        self.track_cache.put(camera_key, track_id, identity=result.identity, score=result.score, embedding=result.embedding)
        result.match_method = "fresh"
        return result

    def has_face(self, image: np.ndarray) -> bool:
        if image is None or image.size == 0:
            return False
        return self._extract_feature(image) is not None

    def recognize_image(self, image: np.ndarray) -> str:
        return self.recognize_with_detail(image).identity

    def recognize_person(self, frame: np.ndarray, bbox) -> str:
        """Find face inside a YOLO person box (head region first)."""
        h, w = frame.shape[:2]
        x1, y1, x2, y2 = self._clamp_bbox(bbox, w, h)
        if x2 <= x1 or y2 <= y1:
            return "unknown"
        head_y2 = y1 + max(40, int((y2 - y1) * 0.6))
        name = self.recognize_image(frame[y1:head_y2, x1:x2])
        if not is_unknown_label(name):
            return name
        return self.recognize_image(frame[y1:y2, x1:x2])

    def recognize_face_box(self, frame: np.ndarray, bbox) -> str:
        """Recognize from a YOLO face box (with padding)."""
        h, w = frame.shape[:2]
        x1, y1, x2, y2 = self._clamp_bbox(bbox, w, h, pad_ratio=0.2)
        if x2 <= x1 or y2 <= y1:
            return "unknown"
        return self.recognize_image(frame[y1:y2, x1:x2])

    def label_detection_detail(
        self,
        frame: np.ndarray,
        cls_id: int,
        yolo_name: str,
        bbox,
        *,
        use_unknown_cache: bool = True,
    ) -> dict:
        """Return label plus optional face embedding for journey ingest.

        ``use_unknown_cache=False`` (offline jobs) labels unmatched faces plain "unknown" and does
        not mint / touch the live temporary ``unknown:Uxxxx`` IDs.
        """
        name_lower = yolo_name.lower()
        meta = {
            "label": yolo_name,
            "face_embedding": [],
            "face_match_score": None,
            "face_match_method": "",
            "face_bbox": None,
            "face_det_score": None,
        }
        h, w = frame.shape[:2]

        def _recognize_crop(x1: int, y1: int, x2: int, y2: int):
            result = self.recognize_with_detail(frame[y1:y2, x1:x2], use_unknown_cache=use_unknown_cache)
            return result, _frame_face_bbox(result.face_bbox, x1, y1, w, h)

        if cls_id == 80 or name_lower == "face":
            x1, y1, x2, y2 = self._clamp_bbox(bbox, w, h, pad_ratio=0.2)
            if x2 <= x1 or y2 <= y1:
                meta["label"] = "unknown"
                return meta
            result, face_bbox = _recognize_crop(x1, y1, x2, y2)
        elif cls_id == 0 or name_lower == "person":
            x1, y1, x2, y2 = self._clamp_bbox(bbox, w, h)
            if x2 <= x1 or y2 <= y1:
                meta["label"] = "unknown"
                return meta
            head_y2 = y1 + max(40, int((y2 - y1) * 0.6))
            result, face_bbox = _recognize_crop(x1, y1, x2, head_y2)
            if not result.embedding:
                # Head crop had no usable face. A face that matched stays as-is — re-running
                # the full crop would mint a second unknown ID. Keep the head face box if the
                # full crop finds nothing to draw.
                retry, retry_box = _recognize_crop(x1, y1, x2, y2)
                if retry.embedding or retry.face_bbox:
                    result = retry
                    face_bbox = retry_box or face_bbox
        else:
            return meta
        meta["label"] = result.identity
        meta["face_embedding"] = result.embedding
        meta["face_match_score"] = round(float(result.score), 4) if result.score else None
        meta["face_match_method"] = result.match_method
        meta["face_bbox"] = face_bbox
        meta["face_det_score"] = round(float(result.face_det_score), 4) if result.face_det_score else None
        return meta

    def label_detection(self, frame: np.ndarray, cls_id: int, yolo_name: str, bbox) -> str:
        return self.label_detection_detail(frame, cls_id, yolo_name, bbox)["label"]
