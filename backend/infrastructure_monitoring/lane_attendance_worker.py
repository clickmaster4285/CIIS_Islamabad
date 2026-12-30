"""Poll Hikvision face readers, keep each picture, and save attendance only when that reader is set for it."""

from __future__ import annotations

import logging
import threading
import time

from django.db import close_old_connections

logger = logging.getLogger(__name__)

_thread: threading.Thread | None = None
_stop = threading.Event()
_INTERVAL_SEC = 25


def _poll() -> None:
    from infrastructure_monitoring.lane_devices import collect_face_attendance
    from infrastructure_monitoring.models import LaneDevice, LaneRole

    devices = LaneDevice.objects.filter(
        is_active=True,
        last_test_ok=True,
        role__in=[LaneRole.FACE_ENTRY, LaneRole.TURNSTILE_FACE],
    )
    for device in devices:
        if not device.ip_address:
            continue
        try:
            result = collect_face_attendance(device)
            if result.get("marked"):
                logger.info("Lane attendance %s: %s", device.name, result.get("message"))
        except Exception:
            logger.exception("Lane attendance poll failed for %s", device.pk)


def _loop() -> None:
    while not _stop.is_set():
        close_old_connections()
        try:
            from infrastructure_monitoring.lane_live import ensure_watchers

            ensure_watchers(_stop)
            _poll()
        except Exception:
            logger.exception("Lane attendance poll failed")
        finally:
            close_old_connections()
        _stop.wait(_INTERVAL_SEC)


def start_lane_attendance_worker() -> bool:
    global _thread
    from cameras.locks import is_leader

    if not is_leader("lane_attendance"):
        return False
    if _thread and _thread.is_alive():
        return True
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="lane-attendance", daemon=True)
    _thread.start()
    logger.info("Lane attendance poll started (every %ss)", _INTERVAL_SEC)
    return True


def stop_lane_attendance_worker() -> None:
    _stop.set()
