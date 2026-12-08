"""Keep cameras running by moving them between GPUs instead of stopping them.

Runs inside the GPU load guard loop (``gpu_guard.check_once``), after every server was checked:

1. Failover. An ML server that has not answered for GPU_FAILOVER_AFTER_SEC gets ALL its
   cameras (pinned ones too: a pinned camera must keep running) moved to the healthy servers,
   least loaded first, never past a server's ``max_cameras``.
2. Overload. ``gpu_guard.shed_for_overload`` asks ``find_target`` for a healthy GPU with room
   before it removes a camera; the camera is moved there and keeps its detections.
3. Placement. Cameras with no server that the guard removed earlier, or that were never given
   one, are placed on the least loaded healthy server with room. A camera an admin unassigned
   on purpose stays unassigned.
4. Balance. While the fullest healthy GPU carries clearly more than the emptiest (load =
   cameras / camera limit, so a GPU with a lower limit gets fewer), one un-pinned camera moves
   from the fullest to the emptiest. A move is only made when the source is still at least as
   loaded as the target afterwards, so cameras never bounce back and forth. This also refills
   a server that came back after a failover.

Healthy = answered the last check, not overloaded, and its GPU memory is not filled by other
programs. At most GPU_BALANCE_MAX_MOVES cameras move per round (each move restarts that
camera's stream for a few seconds), then the balancer waits GPU_BALANCE_COOLDOWN_SEC.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from django.conf import settings

logger = logging.getLogger(__name__)

_last_round_at = 0.0  # monotonic; last balance/placement round that moved something


def _s(name: str, default):
    return getattr(settings, name, default)


def enabled() -> bool:
    return bool(_s("GPU_BALANCE_ENABLED", True))


def _failover_after_sec() -> float:
    return max(20.0, float(_s("GPU_FAILOVER_AFTER_SEC", 90)))


def _max_moves() -> int:
    return max(1, int(_s("GPU_BALANCE_MAX_MOVES", 2)))


def _cooldown_sec() -> float:
    return max(0.0, float(_s("GPU_BALANCE_COOLDOWN_SEC", 60)))


def _default_capacity() -> int:
    # Weight for a server without a camera limit (load = cameras / this)
    return max(1, int(_s("GPU_BALANCE_DEFAULT_CAPACITY", 25)))


# ————————————————————————————————————————————————————————————— load

def capacity(server) -> int:
    return int(server.max_cameras or 0) or _default_capacity()


def load(server, count: int) -> float:
    return count / capacity(server)


def has_room(server, count: int) -> bool:
    limit = int(server.max_cameras or 0)
    return limit <= 0 or count < limit


def is_healthy(server) -> bool:
    """Answered its last check and is fit to take more cameras."""
    from .gpu_guard import _state

    st = _state(server.pk)
    return (
        st.checked
        and st.unreachable_since is None
        and not st.last_overloaded
        and not st.foreign_memory
    )


def is_down(server, now: float | None = None) -> bool:
    from .gpu_guard import _state

    st = _state(server.pk)
    if st.unreachable_since is None:
        return False
    return (now if now is not None else time.monotonic()) - st.unreachable_since >= _failover_after_sec()


def _serves(server, camera) -> bool:
    """Server is allowed to run this camera (servers tied to a site only run that site)."""
    if not server.site_id:
        return True
    return bool(camera.nvr_id) and camera.nvr.site_id == server.site_id


def _active_servers() -> list:
    from .models import RemoteServer

    return list(RemoteServer.objects.filter(is_active=True).order_by("id"))


def _counts(servers) -> dict[int, int]:
    from django.db.models import Count

    from cameras.models import Camera

    out = {s.pk: 0 for s in servers}
    rows = (
        Camera.objects.filter(is_active=True, ml_server_id__in=list(out))
        .values("ml_server_id")
        .annotate(n=Count("id"))
    )
    for row in rows:
        out[row["ml_server_id"]] = row["n"]
    return out


def pick_target(camera, servers, counts: dict[int, int], *, exclude_id: int | None = None):
    """Least loaded healthy server with room that may run this camera, or None."""
    options = [
        s for s in servers
        if s.pk != exclude_id and is_healthy(s) and has_room(s, counts.get(s.pk, 0)) and _serves(s, camera)
    ]
    if not options:
        return None
    return min(options, key=lambda s: (load(s, counts.get(s.pk, 0)), counts.get(s.pk, 0), s.pk))


def find_target(camera, source):
    """For the guard: a healthy GPU with room to take ``camera`` off ``source``."""
    if not enabled():
        return None
    servers = _active_servers()
    return pick_target(camera, servers, _counts(servers), exclude_id=source.pk)


def move_camera(camera, target, *, trigger: str) -> bool:
    from .distribution import assign_camera_to_server

    try:
        assign_camera_to_server(camera.pk, target.pk, enforce_capacity=False, trigger=trigger)
        return True
    except Exception:  # noqa: BLE001 - keep going with the rest
        logger.exception("[gpu-balance] could not move camera %s to %s", camera.pk, target.name)
        return False


def _alert(server, kind: str, reason: str, cameras) -> None:
    from .gpu_guard import create_alert

    try:
        create_alert(server, kind, reason, cameras=cameras)
    except Exception:  # noqa: BLE001
        logger.exception("[gpu-balance] could not create alert")


# ————————————————————————————————————————————————————————————— failover

def failover(server, servers, counts: dict[int, int]) -> int:
    """Move every camera off a server that stopped answering. Returns cameras moved."""
    from .gpu_guard import _assigned_cameras
    from .models import GpuLoadAlertKind

    cameras = sorted(_assigned_cameras(server), key=lambda c: (not c.gpu_pinned, c.pk))
    if not cameras:
        return 0
    moved: list = []
    where: dict[str, int] = {}
    stuck = 0
    for cam in cameras:
        target = pick_target(cam, servers, counts, exclude_id=server.pk)
        if target is None:
            stuck += 1
            continue
        if move_camera(cam, target, trigger="guard_failover"):
            counts[target.pk] = counts.get(target.pk, 0) + 1
            counts[server.pk] = max(0, counts.get(server.pk, 0) - 1)
            moved.append(cam)
            where[target.name] = where.get(target.name, 0) + 1
    if moved or stuck:
        spread = ", ".join(f"{n} to {name}" for name, n in sorted(where.items()))
        msg = f"{server.name} stopped answering. {len(moved)} camera(s) moved to other GPUs ({spread or 'none'})."
        if stuck:
            msg += f" {stuck} camera(s) stay on {server.name}: no other GPU has room."
        logger.warning("[gpu-balance] %s", msg)
        _alert(server, GpuLoadAlertKind.FAILOVER, msg, moved)
    return len(moved)


# ————————————————————————————————————————————————————————————— placement + balance

def _waiting_cameras(servers) -> list:
    """Active cameras without a server that should run: removed by the guard, or never assigned."""
    from cameras.models import Camera

    from .models import CameraGpuEvent, CameraGpuEventAction

    cams = list(
        Camera.objects.filter(
            is_active=True, ml_server__isnull=True, nvr__is_active=True, nvr__site__is_active=True
        ).select_related("nvr", "nvr__site")
    )
    if not cams:
        return []
    # An admin who unassigned a camera on purpose wins: leave it alone.
    last_action: dict[int, tuple[str, str]] = {}
    for ev in (
        CameraGpuEvent.objects.filter(camera_id__in=[c.pk for c in cams])
        .order_by("camera_id", "-created_at", "-id")
        .values("camera_id", "action", "trigger")
    ):
        last_action.setdefault(ev["camera_id"], (ev["action"], ev["trigger"]))
    out = []
    for cam in cams:
        action, trigger = last_action.get(cam.pk, ("", ""))
        if action == CameraGpuEventAction.UNASSIGNED and trigger == "admin":
            continue
        out.append(cam)
    return sorted(out, key=lambda c: (not c.gpu_pinned, c.pk))


def place_waiting(servers, counts: dict[int, int], budget: int) -> list:
    placed = []
    for cam in _waiting_cameras(servers):
        if len(placed) >= budget:
            break
        target = pick_target(cam, servers, counts)
        if target is None:
            continue
        if move_camera(cam, target, trigger="guard_balance"):
            counts[target.pk] = counts.get(target.pk, 0) + 1
            placed.append((cam, target))
    return placed


def _worth_moving(src, dst, counts: dict[int, int]) -> bool:
    """After the move the source must still be at least as loaded as the target (no ping-pong)."""
    cs, cd = counts.get(src.pk, 0), counts.get(dst.pk, 0)
    if cs <= 0 or not has_room(dst, cd):
        return False
    return (cs - 1) / capacity(src) >= (cd + 1) / capacity(dst)


def rebalance(servers, counts: dict[int, int], budget: int) -> list:
    from .gpu_guard import _assigned_cameras, shed_order

    moves = []
    healthy = [s for s in servers if is_healthy(s)]
    if len(healthy) < 2:
        return moves
    for _ in range(budget):
        by_load = sorted(healthy, key=lambda s: (load(s, counts.get(s.pk, 0)), counts.get(s.pk, 0)))
        done = False
        for src in reversed(by_load):
            candidates = shed_order(_assigned_cameras(src))  # un-pinned only
            for dst in by_load:
                if dst.pk == src.pk or not _worth_moving(src, dst, counts):
                    continue
                cam = next((c for c in candidates if _serves(dst, c)), None)
                if cam is None:
                    continue
                if move_camera(cam, dst, trigger="guard_balance"):
                    counts[src.pk] -= 1
                    counts[dst.pk] = counts.get(dst.pk, 0) + 1
                    moves.append((cam, src, dst))
                    done = True
                break
            if done:
                break
        if not done:
            break
    return moves


def balance_once(now: float | None = None) -> dict[str, Any]:
    """One round: failover, then placement of waiting cameras, then balancing."""
    global _last_round_at
    from .models import GpuLoadAlertKind

    result: dict[str, Any] = {"failover": 0, "placed": 0, "balanced": 0}
    if not enabled():
        return result
    now = time.monotonic() if now is None else now
    servers = _active_servers()
    counts = _counts(servers)

    for server in servers:
        if counts.get(server.pk) and is_down(server, now):
            result["failover"] += failover(server, servers, counts)

    if now - _last_round_at < _cooldown_sec():
        return result
    budget = _max_moves()
    placed = place_waiting(servers, counts, budget)
    result["placed"] = len(placed)
    moves = rebalance(servers, counts, budget - len(placed))
    result["balanced"] = len(moves)

    for cam, target in placed:
        logger.info("[gpu-balance] camera %s placed on %s", cam.pk, target.name)
    by_pair: dict[tuple[int, int], list] = {}
    for cam, src, dst in moves:
        logger.info("[gpu-balance] camera %s moved %s -> %s", cam.pk, src.name, dst.name)
        by_pair.setdefault((src.pk, dst.pk), []).append((cam, src, dst))
    for items in by_pair.values():
        src, dst = items[0][1], items[0][2]
        cams = [c for c, _, _ in items]
        _alert(
            src,
            GpuLoadAlertKind.MOVED,
            f"{len(cams)} camera(s) moved from {src.name} ({counts[src.pk] + len(cams)} cameras) to "
            f"{dst.name} to even out the load. Detections continue on the new GPU.",
            cams,
        )
    if placed or moves:
        _last_round_at = now
    return result
