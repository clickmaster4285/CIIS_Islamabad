"""Write CameraGpuEvent rows: the permanent "which camera left / joined which GPU, when, why" log."""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def gpu_label(server) -> str:
    if server is None:
        return ""
    if (server.gpu or "").strip():
        return server.gpu.strip()
    return f"GPU {server.gpu_device}" if server.gpu_device is not None else ""


def camera_label(camera) -> str:
    return (camera.name or camera.code or f"Camera {camera.pk}")[:200]


def _actor_name(actor, trigger: str) -> str:
    if getattr(actor, "pk", None):
        return (actor.get_full_name() or actor.username or "")[:150]
    if trigger.startswith("guard") or trigger in ("pinned_camera", "backfill"):
        return "GPU load guard"
    return "System"


def record_event(
    camera,
    action: str,
    server,
    *,
    trigger: str = "admin",
    reason: str = "",
    metrics: dict[str, Any] | None = None,
    actor=None,
    other_server=None,
) -> None:
    """Best effort: a failed history write must never break an assignment."""
    from .models import CameraGpuEvent

    try:
        on_server = None
        if server is not None:
            on_server = server.assigned_cameras.filter(is_active=True).count()
        CameraGpuEvent.objects.create(
            camera=camera,
            camera_label=camera_label(camera),
            camera_code=(camera.code or "")[:32],
            server=server,
            server_name=(getattr(server, "name", "") or "")[:150],
            gpu_label=gpu_label(server)[:128],
            gpu_device=getattr(server, "gpu_device", None),
            other_server=other_server,
            other_server_name=(getattr(other_server, "name", "") or "")[:150],
            action=action,
            trigger=trigger,
            reason=(reason or "")[:300],
            metrics=metrics or {},
            cameras_on_server=on_server,
            actor=actor if getattr(actor, "pk", None) else None,
            actor_name=_actor_name(actor, trigger),
        )
    except Exception:  # noqa: BLE001
        logger.exception("[gpu-events] could not record %s for camera %s", action, getattr(camera, "pk", None))


def event_dict(e) -> dict[str, Any]:
    return {
        "id": e.pk,
        "camera_id": e.camera_id,
        "camera_label": e.camera_label,
        "camera_code": e.camera_code,
        "server_id": e.server_id,
        "server_name": e.server_name,
        "gpu_label": e.gpu_label,
        "gpu_device": e.gpu_device,
        "other_server_id": e.other_server_id,
        "other_server_name": e.other_server_name,
        "action": e.action,
        "action_label": e.get_action_display(),
        "trigger": e.trigger,
        "trigger_label": e.get_trigger_display(),
        "reason": e.reason,
        "metrics": e.metrics or {},
        "cameras_on_server": e.cameras_on_server,
        "actor_name": e.actor_name,
        "created_at": e.created_at.isoformat() if e.created_at else None,
    }
