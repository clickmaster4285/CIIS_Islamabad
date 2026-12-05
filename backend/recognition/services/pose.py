"""Pose slots for guided staff-photo capture (Add / Edit Staff).

The browser names each guided capture ``pose-<id>.jpg`` and ``users.staff_photos`` keeps the
id in the stored path (``staff/<uuid>__<id>.jpg``) so the pose label survives with the photo.
The ids must match ``frontend/src/lib/face-poses.ts`` (FACE_POSES).
"""

from __future__ import annotations

STAFF_PHOTO_POSES: frozenset[str] = frozenset(
    {
        "front",
        "left_slight",
        "left",
        "right_slight",
        "right",
        "up",
        "down",
        "front_return",
    }
)
