"""IT Super Admin camera ↔ ML server assignment and auto-distribution."""

from __future__ import annotations

import logging
from typing import Iterable

from django.db import transaction
from django.db.models import Count, Q

logger = logging.getLogger(__name__)


def _active_cameras_qs(site_id: int | None = None, location_code: str = ""):
    from cameras.models import Camera

    qs = Camera.objects.filter(
        is_active=True,
        nvr__is_active=True,
        nvr__site__is_active=True,
    ).select_related("nvr", "nvr__site", "ml_server", "gpu_offloaded_from")
    if site_id:
        qs = qs.filter(nvr__site_id=site_id)
    code = (location_code or "").strip()
    if code:
        qs = qs.filter(Q(nvr__site__code__iexact=code) | Q(location__iexact=code))
    return qs.order_by("id")


def _ml_servers_qs(site_id: int | None = None, location_code: str = ""):
    from ops_central.models import RemoteServer

    qs = RemoteServer.objects.filter(is_active=True).select_related("site")
    if site_id:
        qs = qs.filter(Q(site_id=site_id) | Q(site__isnull=True))
    code = (location_code or "").strip()
    if code:
        qs = qs.filter(
            Q(site__code__iexact=code)
            | Q(location_code__iexact=code)
            | Q(site__isnull=True, location_code="")
        )
    return qs.annotate(
        assigned_count=Count("assigned_cameras", filter=Q(assigned_cameras__is_active=True))
    ).order_by("name")


def camera_row(camera) -> dict:
    server = camera.ml_server
    return {
        "id": camera.id,
        "code": camera.code,
        "name": camera.name,
        "channel": camera.channel,
        "nvr_id": camera.nvr_id,
        "nvr_name": camera.nvr.name if camera.nvr_id else "",
        "site_id": camera.nvr.site_id if camera.nvr_id else None,
        "site_code": camera.nvr.site.code if camera.nvr_id else camera.location,
        "site_name": camera.nvr.site.name if camera.nvr_id else "",
        "ml_server_id": camera.ml_server_id,
        "ml_server_name": server.name if server else "",
        "status": camera.status,
        "is_active": camera.is_active,
        "gpu_pinned": bool(getattr(camera, "gpu_pinned", False)),
        "gpu_offloaded_from_id": getattr(camera, "gpu_offloaded_from_id", None),
        "gpu_offloaded_from_name": (
            camera.gpu_offloaded_from.name if getattr(camera, "gpu_offloaded_from_id", None) else ""
        ),
        "gpu_offloaded_at": camera.gpu_offloaded_at.isoformat() if getattr(camera, "gpu_offloaded_at", None) else None,
        "gpu_offload_reason": getattr(camera, "gpu_offload_reason", "") or "",
    }


def server_row(server) -> dict:
    assigned = int(getattr(server, "assigned_count", None) or server.assigned_camera_count)
    max_cam = int(server.max_cameras or 0)
    health = (server.last_health or "").strip().lower()
    if health in ("ok", "healthy", "up", "online"):
        status = "healthy"
    elif health in ("error", "down", "unreachable", "offline"):
        status = "unhealthy"
    elif health:
        status = health
    else:
        status = "unknown"
    return {
        "id": server.id,
        "name": server.name,
        "ml_base_url": server.resolved_ml_base_url(),
        "location_code": server.location_code or "",
        "site_id": server.site_id,
        "site_code": server.site.code if server.site_id else "",
        "site_name": server.site.name if server.site_id else "",
        "gpu": server.gpu or "",
        "gpu_device": server.gpu_device,
        "max_cameras": max_cam,
        "assigned_count": assigned,
        "available_slots": max(0, max_cam - assigned) if max_cam else None,
        "status": status,
        "last_health": server.last_health or "",
        "last_error": server.last_error or "",
        "last_seen_at": server.last_seen_at.isoformat() if server.last_seen_at else None,
        "is_active": server.is_active,
    }


def build_distribution_board(*, site_id: int | None = None, location_code: str = "") -> dict:
    cameras = list(_active_cameras_qs(site_id=site_id, location_code=location_code))
    servers = list(_ml_servers_qs(site_id=site_id, location_code=location_code))

    if (site_id or location_code) and not servers:
        servers = list(_ml_servers_qs())

    unassigned = [camera_row(c) for c in cameras if not c.ml_server_id]
    by_server: dict[int, list] = {s.id: [] for s in servers}
    orphan_assigned: list[dict] = []
    server_ids = set(by_server)
    for cam in cameras:
        if not cam.ml_server_id:
            continue
        row = camera_row(cam)
        if cam.ml_server_id in server_ids:
            by_server[cam.ml_server_id].append(row)
        else:
            orphan_assigned.append(row)

    return {
        "site_id": site_id,
        "location_code": location_code or "",
        "total_cameras": len(cameras),
        "unassigned_count": len(unassigned),
        "ml_server_count": len(servers),
        "unassigned": unassigned,
        "servers": [
            {
                **server_row(s),
                "cameras": by_server.get(s.id, []),
            }
            for s in servers
        ],
        "orphan_assigned": orphan_assigned,
    }


def assign_camera_to_server(
    camera_id: int,
    ml_server_id: int | None,
    *,
    enforce_capacity: bool = True,
    offload_reason: str = "",
    actor=None,
    trigger: str = "admin",
    metrics: dict | None = None,
) -> dict:
    """Assign / move / unassign a camera and route its live stream.

    ``offload_reason`` (GPU load guard only, with ``ml_server_id=None``) records that the camera
    was removed from its GPU for load. Any other assignment clears that record.

    Every change is written to the CameraGpuEvent history (``actor`` = the admin, None = guard).

    A pinned camera moved onto a full server bumps that server's least important un-pinned
    camera (see ``gpu_guard.shed_order``); if every camera there is pinned it is refused.
    """
    from django.utils import timezone

    from cameras.models import Camera
    from ml.camera_sync import route_camera_to_ml_server
    from ops_central.models import RemoteServer

    evicted = None
    with transaction.atomic():
        # Do not select_related() nullable ml_server with select_for_update —
        # that creates an outer join and raises NotSupportedError on Postgres/SQLite.
        camera = (
            Camera.objects.select_related("nvr", "nvr__site")
            .select_for_update()
            .get(pk=camera_id)
        )
        old_server = None
        if camera.ml_server_id:
            old_server = RemoteServer.objects.filter(pk=camera.ml_server_id).first()
        was_offloaded_from_id = camera.gpu_offloaded_from_id
        was_offload_reason = camera.gpu_offload_reason

        new_server = None
        if ml_server_id is not None:
            new_server = RemoteServer.objects.select_for_update().get(
                pk=ml_server_id, is_active=True
            )
            if enforce_capacity and new_server.max_cameras:
                others = list(
                    new_server.assigned_cameras.filter(is_active=True)
                    .exclude(pk=camera.pk)
                    .select_for_update()
                )
                if len(others) >= int(new_server.max_cameras):
                    if not camera.gpu_pinned:
                        raise ValueError(
                            f"{new_server.name} is at capacity ({new_server.max_cameras} cameras). "
                            "Pin this camera to make room for it, or upgrade the server."
                        )
                    from .gpu_guard import shed_order

                    candidates = shed_order(others)
                    if not candidates:
                        raise ValueError(
                            f"{new_server.name} is full and every camera on it is pinned. "
                            "Upgrade the server or raise its camera limit."
                        )
                    evicted = candidates[0]
                    evicted.ml_server = None
                    evicted.gpu_offloaded_from = new_server
                    evicted.gpu_offloaded_at = timezone.now()
                    evicted.gpu_offload_reason = (
                        f"Removed from {new_server.name} to make room for pinned camera "
                        f"{camera.name or camera.code}"
                    )[:200]
                    evicted.save(
                        update_fields=[
                            "ml_server",
                            "gpu_offloaded_from",
                            "gpu_offloaded_at",
                            "gpu_offload_reason",
                            "updated_at",
                        ]
                    )
        camera.ml_server = new_server
        if new_server is None and offload_reason and old_server is not None:
            camera.gpu_offloaded_from = old_server
            camera.gpu_offloaded_at = timezone.now()
            camera.gpu_offload_reason = offload_reason[:200]
        else:
            camera.gpu_offloaded_from = None
            camera.gpu_offloaded_at = None
            camera.gpu_offload_reason = ""
        camera.save(
            update_fields=[
                "ml_server",
                "gpu_offloaded_from",
                "gpu_offloaded_at",
                "gpu_offload_reason",
                "updated_at",
            ]
        )

    camera = Camera.objects.select_related("nvr", "nvr__site", "ml_server", "gpu_offloaded_from").get(pk=camera_id)
    route_result = route_camera_to_ml_server(camera, old_server=old_server)
    _record_assignment_event(
        camera,
        old_server=old_server,
        new_server=new_server,
        offload_reason=offload_reason,
        was_offloaded_from_id=was_offloaded_from_id,
        was_offload_reason=was_offload_reason,
        actor=actor,
        trigger=trigger,
        metrics=metrics,
    )
    if evicted is not None:
        evicted = Camera.objects.select_related("nvr", "nvr__site").get(pk=evicted.pk)
        try:
            route_camera_to_ml_server(evicted, old_server=new_server)
        except Exception:  # noqa: BLE001 - the DB already says unassigned; camera sync will clean up
            logger.exception("[distribution] could not unregister evicted camera %s", evicted.pk)
        from .gpu_events import record_event
        from .models import CameraGpuEventAction

        record_event(
            evicted,
            CameraGpuEventAction.EVICTED,
            new_server,
            trigger="pinned_camera",
            reason=evicted.gpu_offload_reason,
            actor=actor,
        )
        try:
            from ops_central.models import GpuLoadAlertKind

            from .gpu_guard import create_alert

            create_alert(
                new_server,
                GpuLoadAlertKind.EVICTED_FOR_PINNED,
                f"{evicted.name or evicted.code} was removed from {new_server.name} to make room for pinned "
                f"camera {camera.name or camera.code}. Its detections are stopped until you pin it or "
                "upgrade the server.",
                cameras=[evicted],
            )
        except Exception:  # noqa: BLE001
            logger.exception("[distribution] could not create eviction alert")
    return {
        "camera": camera_row(camera),
        "previous_ml_server_id": old_server.id if old_server else None,
        "ml_server_id": camera.ml_server_id,
        "routing": route_result,
        "evicted_camera_id": evicted.pk if evicted is not None else None,
    }


def _record_assignment_event(
    camera,
    *,
    old_server,
    new_server,
    offload_reason: str,
    was_offloaded_from_id,
    was_offload_reason: str,
    actor,
    trigger: str,
    metrics,
) -> None:
    from .gpu_events import record_event
    from .models import CameraGpuEventAction as A

    old_id = old_server.pk if old_server else None
    new_id = new_server.pk if new_server else None
    if old_id == new_id:
        return  # nothing changed
    if new_server is None:
        if offload_reason:
            record_event(
                camera, A.OFFLOADED, old_server, trigger=trigger, reason=offload_reason, metrics=metrics, actor=actor
            )
        else:
            record_event(camera, A.UNASSIGNED, old_server, trigger=trigger, actor=actor)
        return
    if old_server is not None:
        record_event(
            camera,
            A.MOVED,
            new_server,
            trigger=trigger,
            reason=f"Moved from {old_server.name}",
            actor=actor,
            other_server=old_server,
        )
        return
    if not was_offloaded_from_id:
        record_event(camera, A.ASSIGNED, new_server, trigger=trigger, actor=actor)
        return
    # Was removed from a GPU earlier and now runs again.
    if was_offloaded_from_id == new_id:
        reason = "Back on its GPU"
        if was_offload_reason:
            reason += f" (was removed: {was_offload_reason})"
        record_event(camera, A.RESTORED, new_server, trigger=trigger, reason=reason, actor=actor)
        return
    from .models import RemoteServer

    other = RemoteServer.objects.filter(pk=was_offloaded_from_id).first()
    record_event(
        camera,
        A.RESTORED,
        new_server,
        trigger=trigger,
        reason=f"Placed on {new_server.name} (was removed from {getattr(other, 'name', 'another server')})",
        actor=actor,
        other_server=other,
    )


def preview_auto_distribute(*, site_id: int | None = None, location_code: str = "") -> dict:
    """Balanced plan that keeps cameras where they already are when that server has room.

    Each server's capacity is reduced by the cameras it already runs from outside this
    scope (``assigned_count`` minus in-scope assignments), so the plan never overfills a
    node that serves other sites. Only unassigned / orphaned / over-capacity cameras move.
    """
    cameras = list(_active_cameras_qs(site_id=site_id, location_code=location_code))
    servers = list(_ml_servers_qs(site_id=site_id, location_code=location_code))
    if (site_id or location_code) and not servers:
        servers = list(_ml_servers_qs())
    if not servers:
        raise ValueError("No active ML servers available for distribution.")
    if not cameras:
        raise ValueError("No active cameras to distribute.")

    n_servers = len(servers)
    n_cams = len(cameras)
    server_ids = {s.id for s in servers}
    in_scope_by_server: dict[int, int] = {s.id: 0 for s in servers}
    for cam in cameras:
        if cam.ml_server_id in in_scope_by_server:
            in_scope_by_server[cam.ml_server_id] += 1

    capacities: dict[int, int] = {}
    for s in servers:
        outside = max(0, int(getattr(s, "assigned_count", 0) or 0) - in_scope_by_server[s.id])
        if s.max_cameras:
            capacities[s.id] = max(0, int(s.max_cameras) - outside)
        else:
            capacities[s.id] = n_cams

    plan: dict[int, list[int]] = {s.id: [] for s in servers}
    to_place: list[int] = []
    # 1) pinned cameras keep their server first (even past its limit — the GPU guard alerts),
    #    then the other current assignments that still fit
    ordered = sorted(cameras, key=lambda c: (not c.gpu_pinned, c.id))
    for cam in ordered:
        sid = cam.ml_server_id
        if sid in server_ids and (cam.gpu_pinned or len(plan[sid]) < capacities[sid]):
            plan[sid].append(cam.id)
        else:
            to_place.append(cam.id)
    # pinned cameras without a server are placed before the rest
    pinned_ids = {c.id for c in cameras if c.gpu_pinned}
    to_place.sort(key=lambda cid: (cid not in pinned_ids, cid))

    # 2) place the rest on the least-loaded server with room. Cameras that fit nowhere are NOT
    #    piled onto a full server (that is what used to crash GPUs) — they stay where they are
    #    and are reported as unplaced.
    unplaced: list[int] = []
    for cam_id in to_place:
        candidates = sorted(
            servers,
            key=lambda s: (
                len(plan[s.id]) / max(capacities[s.id], 1),
                len(plan[s.id]),
                s.id,
            ),
        )
        placed = False
        for s in candidates:
            if len(plan[s.id]) < capacities[s.id]:
                plan[s.id].append(cam_id)
                placed = True
                break
        if not placed:
            unplaced.append(cam_id)

    current = {c.id: c.ml_server_id for c in cameras}
    recommended = []
    moves = 0
    for s in servers:
        ids = plan[s.id]
        moving = [cid for cid in ids if current.get(cid) != s.id]
        moves += len(moving)
        recommended.append(
            {
                "ml_server_id": s.id,
                "ml_server_name": s.name,
                "max_cameras": s.max_cameras,
                "camera_count": len(ids),
                "camera_ids": ids,
                "moving_camera_ids": moving,
                "existing_load_outside_scope": max(
                    0, int(getattr(s, "assigned_count", 0) or 0) - in_scope_by_server[s.id]
                ),
            }
        )
    return {
        "total_cameras": n_cams,
        "ml_server_count": n_servers,
        "strategy": "balanced_capacity",
        "planned_moves": moves,
        "recommended": recommended,
        "unplaced_camera_ids": unplaced,
        "unplaced_count": len(unplaced),
    }


def apply_auto_distribute(
    *,
    site_id: int | None = None,
    location_code: str = "",
    camera_ids: Iterable[int] | None = None,
    dry_run: bool = False,
    actor=None,
) -> dict:
    preview = preview_auto_distribute(site_id=site_id, location_code=location_code)
    if dry_run:
        return {**preview, "applied": False, "moved": 0}

    allowed = None
    if camera_ids is not None:
        allowed = {int(x) for x in camera_ids}

    moved = 0
    unchanged = 0
    results = []
    warnings: list[str] = []
    for block in preview["recommended"]:
        server_id = block["ml_server_id"]
        moving = set(block.get("moving_camera_ids") or [])
        for cam_id in block["camera_ids"]:
            if allowed is not None and cam_id not in allowed:
                continue
            if cam_id not in moving:
                unchanged += 1  # already on this server: no re-route, no ML churn
                continue
            try:
                result = assign_camera_to_server(
                    cam_id, server_id, enforce_capacity=False, actor=actor, trigger="auto_distribute"
                )
                if result.get("previous_ml_server_id") == server_id:
                    unchanged += 1
                    continue
                moved += 1
                results.append(
                    {
                        "camera_id": cam_id,
                        "ml_server_id": server_id,
                        "previous_ml_server_id": result.get("previous_ml_server_id"),
                        "routing": result.get("routing"),
                    }
                )
                for w in (result.get("routing") or {}).get("warnings") or []:
                    warnings.append(w)
            except Exception as exc:
                warnings.append(f"camera {cam_id}: {exc}")
                logger.exception("[distribution] Failed assigning camera %s", cam_id)

    return {
        **preview,
        "applied": True,
        "moved": moved,
        "unchanged": unchanged,
        "results": results,
        "warnings": warnings,
    }


def unassign_all_cameras_from_server(ml_server_id: int, actor=None) -> dict:
    """Unassign every active camera currently routed to this ML server."""
    from cameras.models import Camera
    from ops_central.models import RemoteServer

    server = RemoteServer.objects.filter(pk=ml_server_id).first()
    if not server:
        raise ValueError("ML server not found.")

    camera_ids = list(
        Camera.objects.filter(is_active=True, ml_server_id=ml_server_id)
        .order_by("id")
        .values_list("id", flat=True)
    )
    moved = 0
    warnings: list[str] = []
    results = []
    for cam_id in camera_ids:
        try:
            result = assign_camera_to_server(cam_id, None, enforce_capacity=False, actor=actor)
            moved += 1
            results.append({"camera_id": cam_id, "routing": result.get("routing")})
            for w in (result.get("routing") or {}).get("warnings") or []:
                warnings.append(w)
        except Exception as exc:
            warnings.append(f"camera {cam_id}: {exc}")
            logger.exception("[distribution] Failed unassigning camera %s", cam_id)

    return {
        "ml_server_id": server.id,
        "ml_server_name": server.name,
        "total": len(camera_ids),
        "unassigned": moved,
        "results": results,
        "warnings": warnings,
    }

