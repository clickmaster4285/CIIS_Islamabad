"""Only one user at a time may watch the All Cities camera wall.

A wall opens one live stream per selected camera, so two people watching it doubles the
load on the NVRs, go2rtc and the hub. The wall page takes a short lease here and renews it
while it is open; when the tab closes (or the browser dies) the lease simply runs out, so
the wall can never stay locked by someone who left.

The lease lives in a file-based cache so every gunicorn worker sees the same holder.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from django.core.cache import caches

logger = logging.getLogger(__name__)

LEASE_SEC = 45  # the page renews every 15 s; three missed renewals free the wall
_CACHE_KEY = "all_cities_wall_lock"
_local_lock = threading.Lock()


def _cache():
    return caches["wall_lock"]


def _display(user) -> str:
    full = ""
    try:
        full = (user.get_full_name() or "").strip()
    except Exception:
        pass
    return full or getattr(user, "username", "") or f"user {user.pk}"


def can_force(user) -> bool:
    """Super admins may take the wall over from someone else."""
    from users.permissions import is_global_admin

    return bool(getattr(user, "is_superuser", False) or is_global_admin(user))


def _current() -> dict[str, Any] | None:
    try:
        rec = _cache().get(_CACHE_KEY)
    except Exception:
        # A half-written cache file (process killed mid-write, e.g. on Windows) fails to
        # unpickle on every read and would 500 the wall forever. Treat it as "no holder".
        logger.warning("wall lock cache entry unreadable; discarding it", exc_info=True)
        try:
            _cache().delete(_CACHE_KEY)
        except Exception:
            pass
        return None
    if not isinstance(rec, dict) or float(rec.get("expires", 0)) <= time.time():
        return None
    return rec


def status_for(user) -> dict[str, Any]:
    rec = _current()
    mine = bool(rec and rec.get("user_id") == user.pk)
    return {
        "locked": rec is not None,
        "held_by_me": mine,
        "holder": None
        if rec is None
        else {"name": rec.get("name", ""), "since": rec.get("since"), "expires_in": max(0, int(rec["expires"] - time.time()))},
        "can_force": can_force(user),
        "lease_seconds": LEASE_SEC,
    }


def acquire(user, *, force: bool = False) -> tuple[bool, dict[str, Any]]:
    """Take or renew the wall. Returns (granted, status)."""
    now = time.time()
    with _local_lock:
        rec = _current()
        if rec is not None and rec.get("user_id") != user.pk and not (force and can_force(user)):
            return False, status_for(user)
        since = rec["since"] if rec is not None and rec.get("user_id") == user.pk else now
        _cache().set(
            _CACHE_KEY,
            {"user_id": user.pk, "name": _display(user), "since": since, "expires": now + LEASE_SEC},
            timeout=LEASE_SEC + 5,
        )
    return True, status_for(user)


def release(user) -> dict[str, Any]:
    with _local_lock:
        rec = _current()
        if rec is not None and rec.get("user_id") == user.pk:
            _cache().delete(_CACHE_KEY)
    return status_for(user)
