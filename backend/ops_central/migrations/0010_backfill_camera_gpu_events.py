"""Write history rows for cameras the GPU guard removed before CameraGpuEvent existed."""

from django.db import migrations


def _trigger(reason: str, alert_kind: str) -> str:
    r = (reason or "").lower()
    if alert_kind == "evicted_for_pinned" or "make room for pinned" in r:
        return "pinned_camera"
    if "its limit is" in r:
        return "guard_limit"
    if "stopped answering" in r:
        return "guard_crash"
    if "overloaded" in r:
        return "guard_overload"
    return "backfill"


def forwards(apps, schema_editor):
    Camera = apps.get_model("cameras", "Camera")
    CameraGpuEvent = apps.get_model("ops_central", "CameraGpuEvent")
    GpuLoadAlert = apps.get_model("ops_central", "GpuLoadAlert")

    alerts = list(GpuLoadAlert.objects.order_by("created_at"))
    for cam in Camera.objects.filter(gpu_offloaded_from__isnull=False).select_related("gpu_offloaded_from"):
        server = cam.gpu_offloaded_from
        if CameraGpuEvent.objects.filter(camera=cam, server=server, action__in=("offloaded", "evicted")).exists():
            continue
        alert = next((a for a in reversed(alerts) if a.server_id == server.pk and cam.pk in (a.camera_ids or [])), None)
        trigger = _trigger(cam.gpu_offload_reason, getattr(alert, "kind", ""))
        gpu = (server.gpu or "").strip() or (f"GPU {server.gpu_device}" if server.gpu_device is not None else "")
        CameraGpuEvent.objects.create(
            camera=cam,
            camera_label=(cam.name or cam.code or f"Camera {cam.pk}")[:200],
            camera_code=(cam.code or "")[:32],
            server=server,
            server_name=server.name[:150],
            gpu_label=gpu[:128],
            gpu_device=server.gpu_device,
            action="evicted" if trigger == "pinned_camera" else "offloaded",
            trigger=trigger,
            reason=(cam.gpu_offload_reason or "")[:300],
            metrics=(alert.metrics if alert else {}) or {},
            actor_name="GPU load guard",
            created_at=cam.gpu_offloaded_at or (alert.created_at if alert else None) or cam.updated_at,
        )


class Migration(migrations.Migration):
    dependencies = [
        ("ops_central", "0009_camera_gpu_event"),
        ("cameras", "0027_gpu_load_guard"),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
