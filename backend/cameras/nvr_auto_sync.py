"""
NVR auto-sync: keep saved cameras in step with every NVR, without pressing "Fetch cameras".

Every NVR_AUTO_SYNC_SEC (default 60) the leader process reads each active NVR's channel list:

- a channel that is new on the NVR -> a Camera is added (every AI service, as "Fetch cameras");
- a camera carries the name its channel has on the NVR; renaming it there renames it here
  (names alone are read again every NVR_NAME_SYNC_SEC, default 5);
- a camera moved to another NVR or channel -> its saved record follows it (same id, history);
- a saved camera whose channel is gone from the NVR -> switched off (is_active=False, so the
  NVR's camera count matches the NVR; history is kept) + an admin alert "Removed from NVR ...".
  It must be missing on NVR_AUTO_SYNC_REMOVED_CHECKS reads in a row (default 2), so one bad
  read changes nothing. It is switched back on if that camera returns on that channel;
- the NVR reports a camera offline and no ML server watches it -> "Offline" + an admin alert.
  Cameras assigned to an ML server are covered by the ML-side offline monitor instead;
- the channel is back (and online) -> those alerts are closed.

An NVR that cannot be read is skipped: nothing is added or removed on a failed read.
Runs inside `manage.py run_background_workers` (one leader process).
"""

from __future__ import annotations

import logging
import threading
import time

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

logger = logging.getLogger(__name__)

REMOVED_PREFIX = "Removed from NVR"
NVR_OFFLINE_PREFIX = "NVR reports camera offline"
# Alerts this module opens and closes; the ML offline monitor leaves them alone.
OWN_REASON_PREFIXES = (REMOVED_PREFIX, NVR_OFFLINE_PREFIX)

_thread: threading.Thread | None = None
_stop = threading.Event()
# camera id -> consecutive reads its channel was missing from its NVR
_missing: dict[int, int] = {}


def is_nvr_sync_reason(reason: str) -> bool:
    return (reason or "").startswith(OWN_REASON_PREFIXES)


def _interval_sec() -> float:
    return max(15.0, float(getattr(settings, "NVR_AUTO_SYNC_SEC", 60)))


def _name_interval_sec() -> float:
    return max(2.0, float(getattr(settings, "NVR_NAME_SYNC_SEC", 5)))


def _removed_checks() -> int:
    return max(1, int(getattr(settings, "NVR_AUTO_SYNC_REMOVED_CHECKS", 2)))


def _set_status(camera, status: str) -> None:
    from city_sync.outbox import sync_update
    from cameras.models import Camera

    if camera.status != status:
        sync_update(Camera.objects.filter(pk=camera.pk), status=status)
        camera.status = status


def _open_alert(camera, reason: str, now) -> bool:
    """Mark offline and open (or re-word) the alert. True when a new alert was opened."""
    from cameras.models import CameraOfflineAlert, CameraStatus

    _set_status(camera, CameraStatus.OFFLINE)
    alert = CameraOfflineAlert.objects.filter(camera=camera, is_open=True).order_by("-went_offline_at").first()
    if alert is None:
        CameraOfflineAlert.objects.create(
            camera=camera,
            location=(camera.location or "").strip(),
            reason=reason[:200],
            went_offline_at=now,
        )
        logger.warning("[nvr-sync] %s: %s", camera.name or camera.pk, reason)
        return True
    if alert.reason != reason[:200]:
        alert.reason = reason[:200]
        alert.save(update_fields=["reason"])
    return False


def _close_own_alerts(camera, now) -> int:
    from cameras.models import CameraOfflineAlert

    closed = 0
    for alert in CameraOfflineAlert.objects.filter(camera=camera, is_open=True):
        if is_nvr_sync_reason(alert.reason):
            alert.is_open = False
            alert.back_online_at = now
            alert.save(update_fields=["is_open", "back_online_at"])
            closed += 1
    return closed


def _notify() -> None:
    try:
        from realtime.sio_app import emit_invalidate

        emit_invalidate(["cameras", "alerts", "notifications"], throttle_sec=2.0)
    except Exception:  # noqa: BLE001 - realtime is optional
        logger.debug("[nvr-sync] realtime emit failed", exc_info=True)


def _retire(camera) -> None:
    """Channel gone from the NVR: switch the camera off so the app's count matches the NVR.

    The row (and its detections/history) is kept; it leaves the ML servers on the next sync.
    """
    if camera.is_active:
        camera.is_active = False
        camera.save(update_fields=["is_active", "updated_at"])  # post_save re-syncs ML
        logger.warning("[nvr-sync] retired %s (channel %s gone from %s)", camera.pk, camera.channel, camera.nvr_id)


def _was_retired_by_sync(camera) -> bool:
    from cameras.models import CameraOfflineAlert

    return CameraOfflineAlert.objects.filter(
        camera=camera, is_open=True, reason__startswith=REMOVED_PREFIX
    ).exists()


def _check_nvr_cameras(nvr, channels: list[dict], now) -> dict[str, int]:
    """Compare the saved cameras of one NVR with what it reports right now."""
    from cameras.models import Camera, CameraStatus
    from cameras.nvr_discovery import _clean_ip, logical_channel

    by_channel = {row["channel"]: row for row in channels}
    opened = closed = retired = restored = 0
    for cam in Camera.objects.filter(nvr=nvr, is_active=False):
        # Switched off by this sync because its channel vanished: switch it back on when the
        # same camera is on that channel again. Cameras an admin switched off stay off.
        row = by_channel.get(logical_channel(cam.channel))
        if row is None or not _was_retired_by_sync(cam):
            continue
        ip = _clean_ip(row.get("ip"))
        if cam.device_ip and ip and ip != cam.device_ip:
            continue
        cam.is_active = True
        cam.save(update_fields=["is_active", "updated_at"])
        restored += 1
    for cam in Camera.objects.filter(nvr=nvr, is_active=True):
        row = by_channel.get(logical_channel(cam.channel))
        if row is None:
            seen = _missing.get(cam.pk, 0) + 1
            _missing[cam.pk] = seen
            if seen >= _removed_checks():
                reason = f"{REMOVED_PREFIX} {nvr.name} (channel {cam.channel} no longer exists on the NVR)"
                opened += int(_open_alert(cam, reason, now))
                _retire(cam)
                _missing.pop(cam.pk, None)
                retired += 1
            continue
        _missing.pop(cam.pk, None)
        watched_by_ml = bool(cam.ml_server_id)
        if not row.get("online") and not watched_by_ml:
            reason = f"{NVR_OFFLINE_PREFIX} ({nvr.name} channel {cam.channel})"
            opened += int(_open_alert(cam, reason, now))
            continue
        closed += _close_own_alerts(cam, now)
        if not watched_by_ml and row.get("online"):
            _set_status(cam, CameraStatus.ONLINE)
    return {"opened": opened, "closed": closed, "retired": retired, "restored": restored}


def sync_once() -> dict[str, int]:
    """One pass over every active NVR. Returns counts for logging/tests."""
    from cameras.models import Nvr
    from cameras.nvr_discovery import NvrDiscoveryError, cached_channel_reader, sync_nvr_cameras

    now = timezone.now()
    read_channels = cached_channel_reader()
    totals = {"added": 0, "moved": 0, "renamed": 0, "opened": 0, "closed": 0, "retired": 0, "restored": 0, "unreadable": 0}
    for nvr in Nvr.objects.filter(is_active=True, site__is_active=True).select_related("site").order_by("id"):
        if read_channels(nvr) is None:
            totals["unreadable"] += 1
            continue  # never remove cameras on a failed read
        try:
            result = sync_nvr_cameras(nvr, read_channels=read_channels, update_names=True)
        except NvrDiscoveryError:
            totals["unreadable"] += 1
            continue
        totals["added"] += len(result["created"])
        totals["moved"] += len(result["moved"])
        totals["renamed"] += len(result["updated_channels"])
        for cam in result["created"]:
            logger.info("[nvr-sync] added %s from %s channel %s", cam.name, nvr.name, cam.channel)
        counts = _check_nvr_cameras(nvr, result["discovered"], now)
        for key in ("opened", "closed", "retired", "restored"):
            totals[key] += counts[key]
    if any(totals[k] for k in ("added", "moved", "renamed", "opened", "closed", "retired", "restored")):
        _notify()
    return totals


def refresh_names() -> int:
    """Copy camera names from every NVR and change nothing else. Returns how many changed."""
    from cameras.models import Camera, Nvr
    from cameras.nvr_discovery import (
        NvrDiscoveryError,
        _clean_ip,
        _take_nvr_name,
        discover_nvr_channels,
        logical_channel,
    )

    renamed = 0
    for nvr in Nvr.objects.filter(is_active=True, site__is_active=True).select_related("site"):
        try:
            by_channel = {row["channel"]: row for row in discover_nvr_channels(nvr)}
        except NvrDiscoveryError:
            continue
        for cam in Camera.objects.filter(nvr=nvr, is_active=True):
            row = by_channel.get(logical_channel(cam.channel))
            if row is None:
                continue
            ip = _clean_ip(row.get("ip"))
            if cam.device_ip and ip and ip != cam.device_ip:
                continue  # another camera is on this channel now: the full pass sorts that out
            renamed += int(_take_nvr_name(cam, row))
    if renamed:
        _notify()
    return renamed


def _loop() -> None:
    next_full = 0.0
    while not _stop.is_set():
        try:
            close_old_connections()
            if time.monotonic() >= next_full:
                next_full = time.monotonic() + _interval_sec()
                sync_once()
            else:
                refresh_names()
        except Exception:  # noqa: BLE001 - keep watching
            logger.exception("[nvr-sync] pass failed")
        finally:
            close_old_connections()
        _stop.wait(_name_interval_sec())


def start_nvr_auto_sync() -> bool:
    global _thread
    if not bool(getattr(settings, "NVR_AUTO_SYNC_ENABLED", True)):
        logger.info("[nvr-sync] disabled (NVR_AUTO_SYNC_ENABLED=false)")
        return False
    from cameras.locks import is_leader

    if not is_leader("nvr_auto_sync"):
        logger.info("[nvr-sync] another process owns it")
        return False
    if _thread and _thread.is_alive():
        return True
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="nvr-auto-sync", daemon=True)
    _thread.start()
    logger.info("[nvr-sync] started (every %ss)", _interval_sec())
    return True


def stop_nvr_auto_sync() -> None:
    _stop.set()
