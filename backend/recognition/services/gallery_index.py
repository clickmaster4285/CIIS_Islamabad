"""The one staff face gallery, and ArcFace search over it (FAISS inner-product, else numpy).

``collect_face_gallery()`` is the only place staff face vectors are gathered:
  * trained webcam enrollments (FaceEnrollment.embedding / .embeddings),
  * HR-approved CCTV samples (FaceSample),
  * staff photo embeddings (Staff.face_embeddings) from the current face model.
Webcam / selfie matching (``best_match``) uses it here, and ``ml.face_sync`` pushes the same
vectors to the ML node, which labels live faces and drives CCTV attendance with them.
"""

from __future__ import annotations

import logging
import threading
import time

import numpy as np

logger = logging.getLogger(__name__)

MATCH_MARGIN = 0.06
SOFT_MISS = 0.28
# A person's score is the mean of their best few vectors: one stray vector cannot carry a match alone.
TOP_PER_IDENTITY = 3
# Newest approved CCTV samples per person that join the gallery.
MAX_SAMPLES_PER_STAFF = 10


def _normalize(vector) -> np.ndarray:
    arr = np.asarray(vector, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    if norm <= 0:
        return arr
    return arr / norm


class GalleryIndex:
    def __init__(self, entries: list[tuple[str, np.ndarray]]):
        self.keys = [key for key, _ in entries]
        if entries:
            self.matrix = np.stack([vec for _, vec in entries]).astype(np.float32)
        else:
            self.matrix = np.zeros((0, 0), dtype=np.float32)
        self._faiss = None
        if len(self.keys) > 0:
            try:
                import faiss

                index = faiss.IndexFlatIP(self.matrix.shape[1])
                index.add(np.ascontiguousarray(self.matrix))
                self._faiss = index
            except Exception:
                self._faiss = None

    def __len__(self) -> int:
        return len(self.keys)

    def search(self, probe, k: int = 8) -> list[tuple[str, float]]:
        if not self.keys:
            return []
        query = _normalize(probe).reshape(1, -1).astype(np.float32)
        if query.shape[1] != self.matrix.shape[1]:
            return []  # probe from another model / size never matches
        if self._faiss is not None:
            scores, ids = self._faiss.search(np.ascontiguousarray(query), min(k, len(self.keys)))
            hits = []
            for score, idx in zip(scores[0], ids[0]):
                if idx < 0:
                    continue
                hits.append((self.keys[int(idx)], float(score)))
            return hits
        scores = (self.matrix @ query.reshape(-1)).astype(np.float32)
        order = np.argsort(-scores)[:k]
        return [(self.keys[int(i)], float(scores[int(i)])) for i in order]


def identity_scores(hits) -> dict[str, float]:
    """(key, similarity) hits -> per-identity score: mean of that identity's top TOP_PER_IDENTITY hits."""
    grouped: dict[str, list[float]] = {}
    for key, score in hits:
        grouped.setdefault(key, []).append(float(score))
    return {
        key: float(np.mean(sorted(scores, reverse=True)[:TOP_PER_IDENTITY]))
        for key, scores in grouped.items()
    }


def decide(scores: dict[str, float], *, threshold: float) -> dict:
    """Best identity from per-identity scores. Ambiguous when the runner-up is within MATCH_MARGIN."""
    ordered = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    if not ordered:
        return {
            "gallery_key": None,
            "best_key": None,
            "confidence": 0.0,
            "second": 0.0,
            "ambiguous": False,
            "soft_miss": False,
        }
    best_key, best_score = ordered[0]
    second = ordered[1][1] if len(ordered) > 1 else -1.0
    ambiguous = best_score >= threshold and second >= 0 and (best_score - second) < MATCH_MARGIN
    matched = not ambiguous and best_score >= threshold
    return {
        "gallery_key": best_key if matched else None,
        "best_key": best_key,
        "confidence": best_score,
        "second": second,
        "ambiguous": ambiguous,
        "soft_miss": not matched and not ambiguous and best_score >= SOFT_MISS,
    }


def best_match(probe, index: GalleryIndex, *, threshold: float) -> dict:
    # Wide search so runner-up identities also get TOP_PER_IDENTITY hits for a fair margin.
    return decide(identity_scores(index.search(probe, k=256)), threshold=threshold)


_lock = threading.Lock()
_index: GalleryIndex | None = None


def face_model_name() -> str:
    """Tag of the ML node's face model (must equal its ML_FACE_MODEL); samples are stored with it."""
    from django.conf import settings

    return str(getattr(settings, "ATTENDANCE_INSIGHTFACE_MODEL", "buffalo_l") or "buffalo_l")


def _is_current_model(model: str) -> bool:
    """False only for vectors explicitly tagged with another model (old ``sface`` rows).

    The ML node tags new vectors ``insightface_<model>``; untagged vectors are kept and left to the
    size check in ``collect_face_gallery``.
    """
    tag = str(model or "").strip().lower()
    if not tag:
        return True
    return tag.startswith("insightface") and tag.endswith(face_model_name().lower())


def _enrollment_entries() -> tuple[list[tuple[str, np.ndarray]], set[int]]:
    from city_sync.identity import local_rows_q
    from recognition.models import FaceEnrollment

    entries: list[tuple[str, np.ndarray]] = []
    trained_staff: set[int] = set()
    # Staff assigned to a city are recognized there only, not by this server's cameras.
    enrollments = FaceEnrollment.objects.filter(local_rows_q("staff__"), is_trained=True, embedding__isnull=False).only(
        "staff_id", "embedding", "embeddings"
    )
    for enrollment in enrollments:
        trained_staff.add(enrollment.staff_id)
        vectors = []
        if enrollment.embedding:
            vectors.append(enrollment.embedding)
        for extra in getattr(enrollment, "embeddings", None) or []:
            if extra:
                vectors.append(extra)
        for vector in vectors:
            arr = _normalize(vector)
            if arr.size and float(np.linalg.norm(arr)) > 0:
                entries.append((enrollment.gallery_key, arr))
    return entries, trained_staff


def _photo_entries() -> list[tuple[str, np.ndarray]]:
    """Staff photo embeddings (HR photos, extracted by the ML node) of the current face model."""
    from city_sync.identity import local_rows_q
    from users.models import Staff

    entries: list[tuple[str, np.ndarray]] = []
    staff_rows = Staff.objects.filter(local_rows_q(), is_deleted=False).only(
        "id", "face_embeddings", "face_embedding", "face_embedding_model"
    )
    for staff in staff_rows.iterator():
        vectors = [
            item.get("embedding")
            for item in (staff.face_embeddings or [])
            if isinstance(item, dict) and _is_current_model(item.get("model"))
        ]
        if not staff.face_embeddings and staff.face_embedding and _is_current_model(staff.face_embedding_model):
            vectors = [staff.face_embedding]  # single-vector rows from before per-photo embeddings
        for vector in vectors:
            arr = _normalize(vector or [])
            if arr.size and float(np.linalg.norm(arr)) > 0:
                entries.append((f"staff-{staff.pk}", arr))
    return entries


def collect_face_gallery() -> list[tuple[str, np.ndarray]]:
    """Every staff face vector as (``staff-<id>``, unit vector) — the single gallery source."""
    entries, trained_staff = _enrollment_entries()
    entries.extend(_approved_sample_entries(trained_staff))
    entries.extend(_photo_entries())
    dims: dict[int, int] = {}
    for _key, vec in entries:
        dims[vec.size] = dims.get(vec.size, 0) + 1
    if len(dims) > 1:
        # Mixed sizes = vectors of an old model still stored. Keep the model the ML node uses.
        keep = max(dims, key=dims.get)
        logger.warning("Face gallery has vectors of sizes %s; using %s-d only (run reembed_faces)", sorted(dims), keep)
        entries = [(key, vec) for key, vec in entries if vec.size == keep]
    return entries


def _load_index() -> GalleryIndex:
    index = GalleryIndex(collect_face_gallery())
    logger.info("Attendance gallery index loaded (%d vectors, faiss=%s)", len(index), index._faiss is not None)
    return index


def _approved_sample_entries(trained_staff: set[int]) -> list[tuple[str, np.ndarray]]:
    """Approved CCTV crops for staff who also have trained photos, from the current model only."""
    from recognition.models import FaceSample

    model_name = face_model_name()
    per_staff: dict[int, int] = {}
    entries: list[tuple[str, np.ndarray]] = []
    samples = FaceSample.objects.filter(
        status=FaceSample.STATUS_APPROVED,
        model_name=model_name,
        staff_id__in=trained_staff,
    ).only("staff_id", "embedding").order_by("-created_at")
    for sample in samples:
        if per_staff.get(sample.staff_id, 0) >= MAX_SAMPLES_PER_STAFF:
            continue
        arr = _normalize(sample.embedding or [])
        if arr.size == 0 or float(np.linalg.norm(arr)) == 0:
            continue
        per_staff[sample.staff_id] = per_staff.get(sample.staff_id, 0) + 1
        entries.append((f"staff-{sample.staff_id}", arr))
    return entries


# Other processes (web workers, run_background_workers) train / approve faces too: every
# FINGERPRINT_CHECK_SECONDS one cheap aggregate query tells us whether the DB gallery changed.
FINGERPRINT_CHECK_SECONDS = 30.0
_fingerprint = None
_checked_at = 0.0


def _db_fingerprint() -> tuple:
    from django.db.models import Count, Max, Q

    from city_sync.identity import local_rows_q
    from recognition.models import FaceEnrollment, FaceSample

    enroll = FaceEnrollment.objects.filter(local_rows_q("staff__"), is_trained=True).aggregate(
        n=Count("id"), changed=Max("updated_at")
    )
    samples = FaceSample.objects.filter(reviewed_at__isnull=False).aggregate(
        approved=Count("id", filter=Q(status=FaceSample.STATUS_APPROVED)), reviewed=Max("reviewed_at"), last=Max("id")
    )
    from django.db.models import Sum

    from users.models import Staff

    # Staff rows bump ``version`` on every synced update (photo / embedding changes included).
    photos = Staff.objects.filter(local_rows_q(), is_deleted=False).aggregate(n=Count("id"), version=Sum("version"))
    return (
        enroll["n"],
        enroll["changed"],
        samples["approved"],
        samples["reviewed"],
        samples["last"],
        photos["n"],
        photos["version"],
    )


def get_gallery_index() -> GalleryIndex:
    global _index, _fingerprint, _checked_at
    with _lock:
        now = time.monotonic()
        if _index is not None and now - _checked_at < FINGERPRINT_CHECK_SECONDS:
            return _index
        try:
            fingerprint = _db_fingerprint()
        except Exception:
            logger.warning("Gallery fingerprint check failed; keeping the loaded index", exc_info=True)
            fingerprint = _fingerprint
        _checked_at = now
        if _index is None or fingerprint != _fingerprint:
            _index = _load_index()
            _fingerprint = fingerprint
        return _index


def invalidate_gallery() -> None:
    """Reload on next use in THIS process; other processes notice the DB change within ~30 s."""
    global _index
    with _lock:
        _index = None
