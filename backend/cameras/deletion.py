"""Delete sites / NVRs / cameras safely while background workers keep writing for those cameras.

The health scanner, object tracker, journey and detection workers insert rows that point at a
camera every few seconds. Deleting an NVR removes tens of thousands of such rows and takes a
while; a row inserted in the middle of that points at a camera that is about to disappear, and
PostgreSQL then rejects the whole delete at COMMIT (IntegrityError → HTTP 500).

Fix: inside one transaction, first lock the affected camera rows (SELECT … FOR UPDATE, in id
order). Any worker insert that references a locked camera now waits for this transaction; when
the delete commits, that insert fails on the worker side (camera gone) instead of breaking the
delete. Everything the delete collects afterwards is therefore complete.
"""

from __future__ import annotations

import logging

from django.db import IntegrityError, OperationalError, transaction
from rest_framework import status
from rest_framework.response import Response

logger = logging.getLogger(__name__)


class DeleteConflict(Exception):
    pass


def delete_locking_cameras(instance, camera_qs) -> None:
    """Delete ``instance`` (a Site, Nvr or Camera) after locking every camera it removes."""
    from .models import Camera

    try:
        with transaction.atomic():
            camera_ids = list(camera_qs.values_list("pk", flat=True))
            if camera_ids:
                # Plain rows only (no joins) so FOR UPDATE is allowed; id order avoids deadlocks
                # between two deletes running at once.
                list(Camera.objects.filter(pk__in=camera_ids).order_by("pk").select_for_update().values_list("pk", flat=True))
            instance.delete()
    except (IntegrityError, OperationalError) as exc:
        logger.warning("[delete] %s %s could not be deleted: %s", type(instance).__name__, instance.pk, exc)
        raise DeleteConflict(str(exc)) from exc


def conflict_response(what: str) -> Response:
    return Response(
        {
            "detail": (
                f"Could not delete this {what}: live data was being written for its cameras at the same "
                "moment. Nothing was deleted. Please try again; if it keeps failing, unassign its cameras "
                "from their ML server first."
            )
        },
        status=status.HTTP_409_CONFLICT,
    )
