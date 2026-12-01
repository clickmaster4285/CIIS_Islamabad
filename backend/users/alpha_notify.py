"""Tell the Alpha AI Tracker that CIIS employees changed, so it syncs right away.

CIIS sends no employee data here: only a "something changed" ping. Alpha then pulls the
full list from /api/integration/alpha/employees/ (users/alpha_integration.py). So a lost ping
costs nothing: Alpha also pulls on its own timer and catches up.

Pings are debounced: many saves within ALPHA_NOTIFY_DEBOUNCE_SEC (a bulk edit, a city-sync
batch) produce one ping. The ping runs in a background thread after the DB commit, so a
slow or offline Alpha never slows or breaks saving staff in CIIS.

Settings (backend/.env):
  ALPHA_SYNC_NOTIFY_URL      Alpha endpoint, e.g. http://<alpha-host>:8000/api/v1/integration/ciis/employees-changed
                             Empty = no pings (Alpha still syncs on its timer).
  ALPHA_INTEGRATION_API_KEY  shared key, sent as the Bearer token.
"""

from __future__ import annotations

import logging
import threading
import urllib.error
import urllib.request

from django.conf import settings
from django.db import transaction

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_timer: threading.Timer | None = None


def _send() -> None:
    global _timer
    with _lock:
        _timer = None
    url = (getattr(settings, "ALPHA_SYNC_NOTIFY_URL", "") or "").strip()
    key = (getattr(settings, "ALPHA_INTEGRATION_API_KEY", "") or "").strip()
    if not url or not key:
        return
    req = urllib.request.Request(
        url,
        data=b'{"source":"ciis","kind":"employees"}',
        method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status >= 300:
                logger.warning("Alpha sync ping returned HTTP %s", resp.status)
    except urllib.error.HTTPError as exc:
        logger.warning("Alpha sync ping refused: HTTP %s (check ALPHA_INTEGRATION_API_KEY)", exc.code)
    except Exception as exc:  # Alpha offline: its timer will catch up
        logger.info("Alpha sync ping not delivered (%s); Alpha will sync on its timer", exc)


def _schedule() -> None:
    global _timer
    delay = float(getattr(settings, "ALPHA_NOTIFY_DEBOUNCE_SEC", 0.2) or 0.2)
    with _lock:
        if _timer is not None:
            return
        _timer = threading.Timer(delay, _send)
        _timer.daemon = True
        _timer.start()


def notify_employees_changed() -> None:
    """Call after any Staff change. Sends at most one ping per debounce window, after commit."""
    if not (getattr(settings, "ALPHA_SYNC_NOTIFY_URL", "") or "").strip():
        return
    transaction.on_commit(_schedule)
