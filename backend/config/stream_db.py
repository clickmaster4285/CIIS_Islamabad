"""Give a request's database connection back before a long streaming response starts.

Django closes (or returns) a request's DB connection only when the response is finished. A live
MJPEG stream is "finished" when the viewer closes the tile, which can be hours later, so every
open camera tile kept one PostgreSQL connection the whole time. With ~50 wall tiles plus the
gunicorn thread pool that filled max_connections (100), and the background workers (CCTV
attendance, detections, journeys) then failed with "remaining connection slots are reserved",
so attendance was not marked.

The stream bodies never use the database, so the connection is closed right before the first
chunk is sent (after the view has finished all its queries). If a body did query later, Django
would simply open a new connection.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def release_db_connections() -> None:
    """Close this thread's open DB connections (skipped inside a transaction)."""
    from django.db import connections

    for conn in connections.all(initialized_only=True):
        try:
            if conn.in_atomic_block:
                continue
            conn.close()
        except Exception:  # noqa: BLE001 - never break the stream over this
            logger.debug("Could not close DB connection %s before streaming", conn.alias, exc_info=True)


class DbReleasingStream:
    """Wraps a streaming body: releases the DB connection before the first chunk."""

    def __init__(self, iterable):
        self._source = iterable
        self._it = iter(iterable)
        self._released = False

    def __iter__(self):
        return self

    def __next__(self):
        if not self._released:
            self._released = True
            release_db_connections()
        return next(self._it)

    def close(self) -> None:
        close = getattr(self._source, "close", None)
        if callable(close):
            close()
