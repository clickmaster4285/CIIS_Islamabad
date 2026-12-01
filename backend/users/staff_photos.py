"""Save and merge multiple staff photos on the Staff row (staff_photos JSON)."""

from __future__ import annotations

import json
import logging
import re
import uuid
from pathlib import Path

from django.core.files.storage import default_storage

from .models import Staff

logger = logging.getLogger(__name__)

MAX_STAFF_PHOTOS = 8


def _normalize_path(path: str) -> str:
    p = str(path or "").strip().replace("\\", "/")
    while p.startswith("/"):
        p = p[1:]
    if p.startswith("media/"):
        p = p[len("media/") :]
    return p


def staff_photo_paths(staff: Staff) -> list[str]:
    raw = getattr(staff, "staff_photos", None)
    if isinstance(raw, list) and raw:
        paths = [_normalize_path(str(item)) for item in raw if str(item or "").strip()]
        paths = [p for p in paths if p]
        if paths:
            return paths[:MAX_STAFF_PHOTOS]
    if staff.profile_image:
        key = _normalize_path(str(staff.profile_image.name or ""))
        return [key] if key else []
    return []


def _media_file_exists(path: str) -> bool:
    norm = _normalize_path(path)
    return bool(norm) and default_storage.exists(norm)


def staff_display_photo_paths(staff: Staff) -> list[str]:
    """Photos to show for this staff member: the HR photos that exist on disk; only when there
    are none, the face-enrollment images (older staff enrolled from the Face Enrollment page)."""
    seen: set[str] = set()
    existing: list[str] = []

    def _add(path: str) -> None:
        norm = _normalize_path(path)
        if not norm or norm in seen or not _media_file_exists(norm):
            return
        seen.add(norm)
        existing.append(norm)

    for path in staff_photo_paths(staff):
        _add(path)
    if existing:
        # The enrollment folder only holds training copies of these same photos (plus a
        # profile crop), so listing it too would show every photo twice.
        return existing

    from django.core.exceptions import ObjectDoesNotExist

    try:
        enrollment = staff.face_enrollment
    except ObjectDoesNotExist:
        enrollment = None
    except Exception:
        enrollment = None

    if enrollment is not None:
        if enrollment.profile_image:
            _add(str(enrollment.profile_image.name or ""))
        folder = _normalize_path(enrollment.dataset_folder or "")
        if folder and default_storage.exists(folder):
            try:
                _dirs, files = default_storage.listdir(folder)
            except OSError:
                files = []
            for name in sorted(files):
                if Path(name).suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}:
                    _add(f"{folder}/{name}")

    return existing


_POSE_NAME_RE = re.compile(r"(?:^|[_-])pose-([a-z_]+)$")
_POSE_PATH_RE = re.compile(r"__([a-z_]+)\.[A-Za-z]+$")


def photo_pose(path: str) -> str:
    """Pose slot a stored staff photo was taken for ("" for older, unlabelled photos)."""
    from recognition.services.pose import STAFF_PHOTO_POSES

    m = _POSE_PATH_RE.search(path or "")
    return m.group(1) if m and m.group(1) in STAFF_PHOTO_POSES else ""


def _unique_staff_path(original_name: str) -> str:
    """staff/<uuid>.<ext>, or staff/<uuid>__<pose>.<ext> when the browser named the file
    "pose-<pose>.jpg" (guided capture), so the pose label survives with the photo."""
    from recognition.services.pose import STAFF_PHOTO_POSES

    ext = Path(original_name or "photo.jpg").suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}:
        ext = ".jpg"
    m = _POSE_NAME_RE.search(Path(original_name or "").stem.lower())
    pose = m.group(1) if m and m.group(1) in STAFF_PHOTO_POSES else ""
    return f"staff/{uuid.uuid4().hex}{'__' + pose if pose else ''}{ext}"


def _save_uploaded_file(uploaded_file) -> str:
    path = _unique_staff_path(getattr(uploaded_file, "name", "photo.jpg"))
    saved = default_storage.save(path, uploaded_file)
    return _normalize_path(saved)


def _parse_keep_paths(request, staff: Staff) -> list[str]:
    """Photos the client wants to keep. Only this staff member's current photos count:
    a path to another employee's photo (or any other media file) is ignored, so it can
    neither be attached to this record nor later deleted through it."""
    raw = request.data.get("staff_photos_keep")
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        items = raw
    else:
        try:
            items = json.loads(str(raw))
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
    if not isinstance(items, list):
        return []
    own = set(staff_photo_paths(staff))
    keep: list[str] = []
    for item in items:
        norm = _normalize_path(str(item or ""))
        if not norm:
            continue
        if norm not in own:
            logger.warning("Ignoring staff_photos_keep path not owned by staff %s: %s", staff.pk, norm)
            continue
        keep.append(norm)
    return keep[:MAX_STAFF_PHOTOS]


def _is_own_upload_path(path: str) -> bool:
    """Files this module wrote: staff/<hex>.<ext>. Anything else is never deleted here."""
    norm = _normalize_path(path)
    return norm.startswith("staff/") and "/" not in norm[len("staff/"):] and ".." not in norm


def _shared_with_other_staff(staff: Staff, path: str) -> bool:
    """True when another staff record still points at this file (or we cannot tell)."""
    others = Staff.objects.exclude(pk=staff.pk)
    try:
        return others.filter(profile_image=path).exists() or others.filter(staff_photos__contains=[path]).exists()
    except Exception:
        logger.debug("Could not check photo sharing for %s", path, exc_info=True)
        return True


def _delete_removed_photos(staff: Staff, new_paths: list[str]) -> None:
    previous = set(staff_photo_paths(staff))
    keep = set(new_paths)
    for path in previous - keep:
        if not _is_own_upload_path(path):
            continue
        if _shared_with_other_staff(staff, path):
            continue
        try:
            if default_storage.exists(path):
                default_storage.delete(path)
        except OSError as exc:
            logger.warning("Could not delete old staff photo %s: %s", path, exc)


def _clear_requested(request) -> bool:
    raw = request.data.get("staff_photos_clear")
    if raw is True:
        return True
    return str(raw or "").strip().lower() in {"1", "true", "yes"}


def apply_staff_photo_uploads(staff: Staff, request) -> bool:
    """
    Merge kept paths + newly uploaded staff_photos files onto staff.staff_photos.
    Sets profile_image to the first path. Returns True when photos changed.
    """
    keep_paths = _parse_keep_paths(request, staff)
    uploads = request.FILES.getlist("staff_photo_files") or request.FILES.getlist("staff_photos")
    new_paths = [_save_uploaded_file(f) for f in uploads if f]

    if not keep_paths and not new_paths and not staff_photo_paths(staff):
        return False

    if keep_paths or new_paths:
        # When the chosen profile is an existing keep path, put keeps first so
        # final_paths[0] (profile_image) matches the UI selection.
        profile_from_keep = str(request.data.get("profile_from_keep") or "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        ordered_sources = [*keep_paths, *new_paths] if profile_from_keep else [*new_paths, *keep_paths]
        merged: list[str] = []
        seen: set[str] = set()
        for path in ordered_sources:
            norm = _normalize_path(path)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            merged.append(norm)
            if len(merged) >= MAX_STAFF_PHOTOS:
                break
        final_paths = merged
    elif _clear_requested(request):
        # Edit form: every photo was removed. Without this flag an empty keep list
        # looks like "photos not sent" and the old photos silently stayed.
        final_paths = []
    else:
        final_paths = staff_photo_paths(staff)

    previous = staff_photo_paths(staff)
    changed = previous != final_paths

    if changed:
        _delete_removed_photos(staff, final_paths)

    staff.staff_photos = final_paths
    if final_paths:
        staff.profile_image.name = final_paths[0]
    elif staff.profile_image:
        staff.profile_image = None

    staff.save(update_fields=["staff_photos", "profile_image"])
    return changed or bool(new_paths)
