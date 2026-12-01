"""Live state of a staff member's attendance face training, for the staff pages.

Training runs after the save, on a background thread (users/face_sync_async.py), so the
enrollment row alone cannot tell "still training" from "training failed". The job records its
state in ``<MEDIA_ROOT>/dataset/staff_<pk>/training_status.json``:

    {"state": "training", "at": <epoch>}               while the job runs
    {"state": "failed", "error": "...", "at": <epoch>}  when it could not build the embeddings

and deletes the file when it finishes (trained, or too few usable photos). A file is used rather
than memory so every server process sees it, and rather than a DB column so the shared database
needs no migration.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)

STATUS_FILE = "training_status.json"
# A "training" mark older than this is left over from a server that stopped mid-job.
TRAINING_STALE_SECONDS = 15 * 60


def _status_path(staff_pk: int) -> Path:
    return Path(settings.MEDIA_ROOT) / "dataset" / f"staff_{staff_pk}" / STATUS_FILE


def _write(staff_pk: int, data: dict) -> None:
    path = _status_path(staff_pk)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**data, "at": time.time()}), encoding="utf-8")
    except OSError:
        logger.warning("Could not write %s", path)


def mark_training(staff_pk: int) -> None:
    _write(staff_pk, {"state": "training"})


def mark_failed(staff_pk: int, error: str) -> None:
    _write(staff_pk, {"state": "failed", "error": (error or "Training failed")[:500]})


def mark_finished(staff_pk: int) -> None:
    try:
        _status_path(staff_pk).unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not remove %s", _status_path(staff_pk))


def read_training_status(staff_pk: int) -> dict | None:
    """{"state": "training"} or {"state": "failed", "error": str}, else None."""
    try:
        data = json.loads(_status_path(staff_pk).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    state = data.get("state")
    if state == "training":
        if time.time() - float(data.get("at") or 0) > TRAINING_STALE_SECONDS:
            return None
        return {"state": "training"}
    if state == "failed":
        return {"state": "failed", "error": str(data.get("error") or "Training failed")}
    return None
