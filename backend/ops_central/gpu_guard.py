"""GPU load guard — keeps ML servers from being driven into a crash by too many cameras.

Technique: admission control + load shedding with priorities (the same idea power grids and
web servers use: when demand exceeds capacity, drop the least important load first instead of
letting the whole system fall over).

Every GPU_GUARD_CHECK_SEC the leader process looks at each active ML server:

1. Hard limit (admission control). If more cameras are assigned than ``max_cameras``, the
   extra un-pinned cameras are removed right away. Nothing is measured; this is the guard
   that stops "31 cameras on a 25-camera GPU" before the GPU even sees them.

2. Measured overload (load shedding). The ML node's ``/live/metrics`` reports GPU memory, GPU
   utilisation and host RAM. When a limit is exceeded for GPU_GUARD_STRIKES checks in a row
   (so a short spike does nothing), the guard removes a small batch of un-pinned cameras
   (GPU_GUARD_SHED_FRACTION of the server, at least 1), waits GPU_GUARD_COOLDOWN_SEC for the
   GPU to settle, and checks again. It also lowers the server's ``max_cameras`` to what is
   left, so auto-distribute and manual assignment cannot fill it up again.

3. Crash detection. If a server that was overloaded stops answering, it most likely crashed
   from the load; the guard sheds a batch so it comes back up with fewer cameras.

Pinned cameras (``Camera.gpu_pinned``, set by Admin / IT Admin / IT Super Admin) are never
removed. If the pinned cameras alone are more than the server can carry, the guard only
alerts: the server must be upgraded or cameras moved by hand.

Removed cameras keep ``gpu_offloaded_from`` / ``gpu_offloaded_at`` / ``gpu_offload_reason``
so the admin sees why detections stopped. They come back when an admin pins them (they are
re-assigned to their server, bumping an un-pinned camera if it is full) or assigns them again.
Every action creates a ``GpuLoadAlert`` for the header bell.

One incident never removes more than GPU_GUARD_MAX_SHED_FRACTION of the cameras the server
had when it started (protects against memory that the GPU never gives back).
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import requests
from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

logger = logging.getLogger(__name__)

_thread: threading.Thread | None = None
_stop = threading.Event()


# ————————————————————————————————————————————————————————————— settings


def _s(name: str, default):
    return getattr(settings, name, default)


def _check_sec() -> float:
    return max(5.0, float(_s("GPU_GUARD_CHECK_SEC", 20)))


def _strikes_needed() -> int:
    return max(1, int(_s("GPU_GUARD_STRIKES", 3)))


def _cooldown_sec() -> float:
    return max(0.0, float(_s("GPU_GUARD_COOLDOWN_SEC", 120)))


def _healthy_reset_sec() -> float:
    return max(0.0, float(_s("GPU_GUARD_HEALTHY_RESET_SEC", 300)))


# ————————————————————————————————————————————————————————————— state


@dataclass
class ServerState:
    strikes: int = 0  # consecutive overloaded samples
    unreachable: int = 0  # consecutive failed metric fetches
    last_overloaded: bool = False  # last sample we got was overloaded
    last_reasons: list[str] = field(default_factory=list)
    last_metrics: dict[str, Any] = field(default_factory=dict)
    last_shed_at: float = 0.0  # monotonic
    healthy_since: float | None = None  # monotonic
    incident_start_count: int = 0  # cameras on the server when this incident began
    incident_shed: int = 0
    incident_limit_alerted: bool = False
    checked: bool = False  # at least one check ran since the process started
    unreachable_since: float | None = None  # monotonic; first failed fetch of the current outage
    foreign_memory: bool = False  # last sample: GPU memory filled by other programs

    def reset_incident(self) -> None:
        self.incident_start_count = 0
        self.incident_shed = 0
        self.incident_limit_alerted = False


_states: dict[int, ServerState] = {}


def _state(server_id: int) -> ServerState:
    return _states.setdefault(server_id, ServerState())


# ————————————————————————————————————————————————————————————— metrics


def fetch_metrics(base_url: str) -> dict[str, Any] | None:
    """Summary + system numbers from one ML node; None when it did not answer."""
    from ml.client import ml_auth_headers

    try:
        resp = requests.get(
            f"{base_url.rstrip('/')}/live/metrics",
            params={"cameras": "false"},
            timeout=6,
            headers={"Accept": "application/json", **ml_auth_headers()},
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except (requests.RequestException, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _num(value) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def compact_metrics(data: dict[str, Any] | None) -> dict[str, Any]:
    """The few numbers worth storing on an alert."""
    if not isinstance(data, dict):
        return {}
    system = data.get("system") if isinstance(data.get("system"), dict) else {}
    gpu = system.get("gpu") if isinstance(system.get("gpu"), dict) else {}
    host = system.get("host") if isinstance(system.get("host"), dict) else {}
    summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    out = {
        "gpu_util_pct": _num(gpu.get("util_pct")),
        "gpu_mem_used_mb": _num(gpu.get("mem_used_mb")),
        "gpu_mem_total_mb": _num(gpu.get("mem_total_mb")),
        "gpu_ml_mem_mb": _num(gpu.get("ml_mem_mb")),
        "gpu_other_mem_mb": _num(gpu.get("other_mem_mb")),
        "gpu_other_process_count": gpu.get("other_process_count"),
        "host_ram_pct": _num(host.get("ram_pct")),
        "cameras_connected": summary.get("cameras_connected"),
        "cameras_starved": summary.get("cameras_starved"),
    }
    return {k: v for k, v in out.items() if v is not None}


def overload_reasons(data: dict[str, Any] | None) -> list[str]:
    """Why this ML node is overloaded (empty list = fine). Pure function — easy to test.

    - GPU memory near full  → the next camera / batch hits CUDA out-of-memory and the process dies.
    - Host RAM near full     → the OS starts swapping / OOM-killing and the whole server hangs.
    - GPU at 100% AND cameras starving → the GPU cannot keep up; frames queue up and memory grows.
      (High utilisation alone is fine — a busy GPU is a well-used GPU.)
    """
    m = compact_metrics(data)
    reasons: list[str] = []

    used, total = m.get("gpu_mem_used_mb"), m.get("gpu_mem_total_mb")
    mem_limit = float(_s("GPU_GUARD_MEM_PCT", 92))
    if used is not None and total:
        pct = 100.0 * used / total
        # Removing cameras only frees the ML service's own memory: when other programs hold
        # more of the GPU than the ML service does, it is not a camera overload.
        if pct >= mem_limit and not foreign_memory_message(data):
            reasons.append(f"GPU memory {pct:.0f}% ({used / 1024:.1f} of {total / 1024:.1f} GB)")

    ram = m.get("host_ram_pct")
    if ram is not None and ram >= float(_s("GPU_GUARD_HOST_RAM_PCT", 92)):
        reasons.append(f"Server RAM {ram:.0f}%")

    util = m.get("gpu_util_pct")
    connected = int(m.get("cameras_connected") or 0)
    starved = int(m.get("cameras_starved") or 0)
    starve_ratio = float(_s("GPU_GUARD_STARVED_RATIO", 0.2))
    if (
        util is not None
        and util >= float(_s("GPU_GUARD_UTIL_PCT", 97))
        and connected > 0
        and starved / connected >= starve_ratio
    ):
        reasons.append(f"GPU {util:.0f}% busy and {starved} of {connected} cameras not getting detections")

    return reasons


def foreign_memory_message(data: dict[str, Any] | None) -> str:
    """Non-empty when the GPU is over its memory limit mainly because of OTHER programs."""
    m = compact_metrics(data)
    used, total = m.get("gpu_mem_used_mb"), m.get("gpu_mem_total_mb")
    ml, other = m.get("gpu_ml_mem_mb"), m.get("gpu_other_mem_mb")
    if used is None or not total or ml is None or other is None:
        return ""  # older ML build: no per-process split, keep the old behaviour
    pct = 100.0 * used / total
    if pct < float(_s("GPU_GUARD_MEM_PCT", 92)) or other <= ml:
        return ""
    n = m.get("gpu_other_process_count")
    return (
        f"GPU memory {pct:.0f}% full, but {other / 1024:.1f} GB is used by "
        f"{n if n is not None else 'other'} other program(s) on this GPU and only {ml / 1024:.1f} GB by the ML "
        "service. Removing cameras would not help, so none were removed."
    )


# ————————————————————————————————————————————————————————————— shedding


def shed_order(cameras) -> list:
    """Un-pinned cameras in the order they are removed: most AI models first, then newest."""
    candidates = [c for c in cameras if not c.gpu_pinned]
    return sorted(candidates, key=lambda c: (-len(c.purpose_list()), -c.pk))


def _camera_label(camera) -> str:
    return f"{camera.name or camera.code or f'Camera {camera.pk}'} ({camera.code or camera.pk})"


def _notify() -> None:
    try:
        from realtime.sio_app import emit_invalidate

        emit_invalidate(["cameras", "alerts", "notifications"], throttle_sec=2.0)
    except Exception:  # noqa: BLE001 - realtime is optional
        logger.debug("[gpu-guard] realtime emit failed", exc_info=True)


def create_alert(server, kind: str, reason: str, cameras=(), metrics=None, max_before=None, max_after=None):
    from ops_central.models import GpuLoadAlert

    alert = GpuLoadAlert.objects.create(
        server=server,
        server_name=getattr(server, "name", "") or "",
        kind=kind,
        reason=reason[:300],
        camera_ids=[c.pk for c in cameras],
        camera_labels=[_camera_label(c) for c in cameras],
        metrics=metrics or {},
        max_cameras_before=max_before,
        max_cameras_after=max_after,
    )
    _notify()
    return alert


def _recent_unacked_alert(server, kind: str, hours: int = 6):
    from datetime import timedelta

    from ops_central.models import GpuLoadAlert

    return (
        GpuLoadAlert.objects.filter(
            server=server,
            kind=kind,
            acknowledged_at__isnull=True,
            created_at__gte=timezone.now() - timedelta(hours=hours),
        )
        .order_by("-created_at")
        .first()
    )


def _assigned_cameras(server) -> list:
    from cameras.models import Camera

    return list(
        Camera.objects.filter(is_active=True, ml_server_id=server.pk).select_related("nvr", "nvr__site").order_by("id")
    )


def offload_cameras(server, cameras, reason: str, *, trigger: str = "guard_overload", metrics=None) -> list:
    """Unassign these cameras from ``server`` (stops their detections) and record why."""
    from .distribution import assign_camera_to_server

    done = []
    for cam in cameras:
        try:
            assign_camera_to_server(
                cam.pk, None, enforce_capacity=False, offload_reason=reason, trigger=trigger, metrics=metrics
            )
            done.append(cam)
            logger.warning("[gpu-guard] %s removed from %s: %s", _camera_label(cam), server.name, reason)
        except Exception:  # noqa: BLE001 - keep going with the rest
            logger.exception("[gpu-guard] could not remove camera %s from %s", cam.pk, server.name)
    return done


def _alert_pinned_over_capacity(server, pinned_count: int, metrics=None) -> None:
    from ops_central.models import GpuLoadAlertKind

    if _recent_unacked_alert(server, GpuLoadAlertKind.PINNED_OVER_CAPACITY):
        return  # already told the admins; do not spam the bell every 20 s
    create_alert(
        server,
        GpuLoadAlertKind.PINNED_OVER_CAPACITY,
        f"{server.name} is overloaded but its {pinned_count} remaining cameras are all pinned. "
        "Nothing was removed. Upgrade the server, raise its limit, or move cameras to another ML server.",
        metrics=metrics,
    )


def _alert_foreign_memory(server, message: str, metrics=None) -> None:
    from ops_central.models import GpuLoadAlertKind

    if _recent_unacked_alert(server, GpuLoadAlertKind.FOREIGN_MEMORY):
        return
    create_alert(server, GpuLoadAlertKind.FOREIGN_MEMORY, message, metrics=metrics)


def enforce_hard_limit(server) -> list:
    """Admission control: remove un-pinned cameras above ``max_cameras``. Returns removed cameras."""
    from ops_central.models import GpuLoadAlertKind

    limit = int(server.max_cameras or 0)
    if limit <= 0:
        return []
    cameras = _assigned_cameras(server)
    excess = len(cameras) - limit
    if excess <= 0:
        return []
    victims = shed_order(cameras)[:excess]
    pinned = len(cameras) - len(shed_order(cameras))
    removed = []
    if victims:
        reason = f"{server.name} had {len(cameras)} cameras, its limit is {limit}"
        # Move to a GPU with room first; remove only what fits nowhere.
        from . import gpu_balancer

        moved = []
        rest = []
        for cam in victims:
            target = gpu_balancer.find_target(cam, server)
            if target is not None and gpu_balancer.move_camera(cam, target, trigger="guard_balance"):
                moved.append(cam)
            else:
                rest.append(cam)
        if moved:
            create_alert(
                server,
                GpuLoadAlertKind.MOVED,
                f"{len(moved)} camera(s) moved off {server.name} to other GPUs: {len(cameras)} assigned but "
                f"the limit is {limit}. Detections continue on the new GPU.",
                cameras=moved,
            )
        victims = rest
    if victims:
        removed = offload_cameras(server, victims, reason, trigger="guard_limit")
        if removed:
            create_alert(
                server,
                GpuLoadAlertKind.OFFLOADED,
                f"{len(removed)} camera(s) removed from {server.name}: {len(cameras)} assigned but the limit is "
                f"{limit}. Their detections are stopped until you pin them or upgrade the server.",
                cameras=removed,
            )
    if pinned > limit:
        _alert_pinned_over_capacity(server, pinned)
    return removed


def shed_for_overload(
    server, st: ServerState, reason: str, metrics: dict[str, Any], trigger: str = "guard_overload"
) -> list:
    """Load shedding: remove one batch of un-pinned cameras and lower the server's limit."""
    from ops_central.models import GpuLoadAlertKind, RemoteServer

    cameras = _assigned_cameras(server)
    if not cameras:
        return []
    if st.incident_start_count == 0:
        st.incident_start_count = len(cameras)

    candidates = shed_order(cameras)
    if not candidates:
        _alert_pinned_over_capacity(server, len(cameras), metrics)
        return []

    max_fraction = float(_s("GPU_GUARD_MAX_SHED_FRACTION", 0.5))
    budget = math.ceil(st.incident_start_count * max_fraction) - st.incident_shed
    if budget <= 0:
        if not st.incident_limit_alerted:
            st.incident_limit_alerted = True
            create_alert(
                server,
                GpuLoadAlertKind.OFFLOADED,
                f"{server.name} is still overloaded ({reason}) after {st.incident_shed} camera(s) were removed. "
                "The guard stopped removing more. Restart the ML service on that server and check it.",
                metrics=metrics,
            )
        return []

    step = max(1, math.ceil(len(cameras) * float(_s("GPU_GUARD_SHED_FRACTION", 0.10))))
    victims = candidates[: min(step, budget)]

    # First choice: move the camera to a healthy GPU with room, so its detections continue.
    from . import gpu_balancer

    moved: list = []
    moved_to: dict[str, int] = {}
    to_remove = []
    for cam in victims:
        target = gpu_balancer.find_target(cam, server)
        if target is not None and gpu_balancer.move_camera(cam, target, trigger="guard_balance"):
            moved.append(cam)
            moved_to[target.name] = moved_to.get(target.name, 0) + 1
        else:
            to_remove.append(cam)
    removed = (
        offload_cameras(server, to_remove, f"{server.name} overloaded: {reason}", trigger=trigger, metrics=metrics)
        if to_remove
        else []
    )
    if not removed and not moved:
        return []
    st.incident_shed += len(removed) + len(moved)
    st.last_shed_at = time.monotonic()
    st.strikes = 0

    # Learn the safe size: the server must not be filled back up to where it broke.
    remaining = len(cameras) - len(removed) - len(moved)
    before = int(server.max_cameras or 0)
    after = before
    if before == 0 or remaining < before:
        after = max(1, remaining)
        RemoteServer.objects.filter(pk=server.pk).update(max_cameras=after)
        server.max_cameras = after

    limit_note = f"Camera limit lowered from {before or 'unlimited'} to {after}."
    if moved:
        spread = ", ".join(f"{n} to {name}" for name, n in sorted(moved_to.items()))
        create_alert(
            server,
            GpuLoadAlertKind.MOVED,
            f"{len(moved)} camera(s) moved off {server.name} because it was overloaded ({reason}): {spread}. "
            f"Detections continue on the new GPU. {limit_note}",
            cameras=moved,
            metrics=metrics,
            max_before=before or None,
            max_after=after,
        )
    if removed:
        create_alert(
            server,
            GpuLoadAlertKind.OFFLOADED,
            f"{len(removed)} camera(s) removed from {server.name} because it was overloaded ({reason}) and no "
            f"other GPU had room. {limit_note} Their detections are stopped until a GPU has room again "
            "(they are put back automatically), you pin them, or the server is upgraded.",
            cameras=removed,
            metrics=metrics,
            max_before=before or None,
            max_after=after,
        )
    return removed + moved


# ————————————————————————————————————————————————————————————— main loop


def check_server(server, fetch: Callable[[str], dict | None] = fetch_metrics) -> dict[str, Any]:
    st = _state(server.pk)
    now = time.monotonic()
    result: dict[str, Any] = {"server_id": server.pk, "removed": 0}

    removed = enforce_hard_limit(server)
    result["removed"] += len(removed)

    base = (server.resolved_ml_base_url() or "").strip()
    if not base:
        return result
    data = fetch(base)

    st.checked = True
    if data is None:
        st.unreachable += 1
        if st.unreachable_since is None:
            st.unreachable_since = now
        result["reachable"] = False
        from . import gpu_balancer

        if gpu_balancer.enabled():
            # The balancer moves every camera to the other GPUs once the server has been
            # silent long enough (failover); nothing is stopped here.
            return result
        # Answered as overloaded, then went silent: it most likely fell over from the load.
        if (
            st.last_overloaded
            and st.unreachable >= _strikes_needed()
            and now - st.last_shed_at >= _cooldown_sec()
        ):
            reason = "stopped answering while overloaded (" + "; ".join(st.last_reasons or ["unknown"]) + ")"
            result["removed"] += len(shed_for_overload(server, st, reason, st.last_metrics, trigger="guard_crash"))
            st.last_overloaded = False  # one batch per crash; it must report overload again
        return result

    st.unreachable = 0
    st.unreachable_since = None
    result["reachable"] = True
    foreign = foreign_memory_message(data)
    st.foreign_memory = bool(foreign)
    if foreign:
        result["foreign_memory"] = foreign
        _alert_foreign_memory(server, foreign, compact_metrics(data))
    reasons = overload_reasons(data)
    result["reasons"] = reasons
    if not reasons:
        st.strikes = 0
        st.last_overloaded = False
        if st.healthy_since is None:
            st.healthy_since = now
        if st.incident_start_count and now - st.healthy_since >= _healthy_reset_sec():
            logger.info("[gpu-guard] %s healthy again — incident closed", server.name)
            st.reset_incident()
        return result

    st.healthy_since = None
    st.strikes += 1
    st.last_overloaded = True
    st.last_reasons = reasons
    st.last_metrics = compact_metrics(data)
    logger.warning(
        "[gpu-guard] %s overloaded (%s/%s): %s", server.name, st.strikes, _strikes_needed(), "; ".join(reasons)
    )
    if st.strikes >= _strikes_needed() and now - st.last_shed_at >= _cooldown_sec():
        result["removed"] += len(shed_for_overload(server, st, "; ".join(reasons), st.last_metrics))
    return result


def check_once(fetch: Callable[[str], dict | None] = fetch_metrics) -> list[dict[str, Any]]:
    from ops_central.models import RemoteServer

    out = []
    for server in RemoteServer.objects.filter(is_active=True).order_by("id"):
        try:
            out.append(check_server(server, fetch=fetch))
        except Exception:  # noqa: BLE001 - one bad server must not stop the others
            logger.exception("[gpu-guard] check failed for %s", server.name)
    try:
        from .gpu_balancer import balance_once

        balance_once()
    except Exception:  # noqa: BLE001
        logger.exception("[gpu-balance] round failed")
    return out


def _loop() -> None:
    while not _stop.is_set():
        try:
            close_old_connections()
            check_once()
        except Exception:  # noqa: BLE001
            logger.exception("[gpu-guard] check failed")
        finally:
            close_old_connections()
        _stop.wait(_check_sec())


def start_gpu_guard() -> bool:
    """Start the guard thread if this process is the leader. Returns True if running."""
    global _thread
    if not bool(_s("GPU_GUARD_ENABLED", True)):
        return False
    from cameras.locks import is_leader

    if not is_leader("gpu_load_guard"):
        return False
    if _thread and _thread.is_alive():
        return True
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="gpu-load-guard", daemon=True)
    _thread.start()
    logger.info("[gpu-guard] started (every %ss, %s strikes, cooldown %ss)", _check_sec(), _strikes_needed(), _cooldown_sec())
    return True


def stop_gpu_guard() -> None:
    _stop.set()


# ————————————————————————————————————————————————————————————— pinning


PIN_ROLES = frozenset({"ADMIN", "IT_SUPERADMIN", "IT_ADMIN"})


def can_pin(user) -> bool:
    return bool(
        user
        and user.is_authenticated
        and (getattr(user, "is_superuser", False) or (getattr(user, "role", "") or "").upper() in PIN_ROLES)
    )


def set_camera_pinned(camera_id: int, pinned: bool, user=None) -> dict[str, Any]:
    """Pin / unpin a camera. Pinning an offloaded camera puts it back on its GPU."""
    from cameras.models import Camera
    from ops_central.models import RemoteServer

    from .distribution import assign_camera_to_server, camera_row

    from .gpu_events import record_event
    from .models import CameraGpuEventAction

    camera = Camera.objects.select_related("ml_server", "gpu_offloaded_from").get(pk=camera_id)
    was_pinned = camera.gpu_pinned
    now = timezone.now()
    if pinned != was_pinned:
        record_event(
            camera,
            CameraGpuEventAction.PINNED if pinned else CameraGpuEventAction.UNPINNED,
            camera.ml_server or camera.gpu_offloaded_from,
            trigger="admin",
            reason="Marked important: never removed from its GPU" if pinned else "No longer protected from removal",
            actor=user,
        )
    if pinned:
        Camera.objects.filter(pk=camera_id).update(gpu_pinned=True, gpu_pinned_by=user, gpu_pinned_at=now)
    else:
        Camera.objects.filter(pk=camera_id).update(gpu_pinned=False, gpu_pinned_by=None, gpu_pinned_at=None)

    restored = None
    restore_error = ""
    if pinned and not camera.ml_server_id and camera.gpu_offloaded_from_id:
        server = RemoteServer.objects.filter(pk=camera.gpu_offloaded_from_id, is_active=True).first()
        if server is None:
            restore_error = "The ML server it was removed from is no longer active. Assign it by hand."
        else:
            try:
                restored = assign_camera_to_server(camera_id, server.pk, enforce_capacity=True, actor=user)
            except ValueError as exc:
                restore_error = str(exc)

    camera = Camera.objects.select_related("nvr", "nvr__site", "ml_server", "gpu_offloaded_from").get(pk=camera_id)
    return {
        "camera": camera_row(camera),
        "restored": restored is not None,
        "restore_error": restore_error,
        "evicted_camera_id": (restored or {}).get("evicted_camera_id"),
    }
