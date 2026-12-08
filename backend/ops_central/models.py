from django.conf import settings
from django.db import models
from django.utils import timezone

from config.field_crypto import EncryptedCharField


class ConnectionMode(models.TextChoices):
    ML = "ml", "ML service only"
    DJANGO = "django", "Full CIIS (Django + ML)"


class RemoteServer(models.Model):
    """Remote location for Central Ops — ML node or full CIIS Django."""

    name = models.CharField(max_length=150, help_text="Display name e.g. DI Khan ML")
    location_code = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Optional site code e.g. DI_KHAN",
    )
    connection_mode = models.CharField(
        max_length=16,
        choices=ConnectionMode.choices,
        default=ConnectionMode.ML,
        help_text="ml = cameras from that ML /live/status; django = full remote API",
    )
    base_url = models.URLField(
        max_length=500,
        blank=True,
        default="",
        help_text="Django API root (django mode). Optional in ml mode.",
    )
    ml_base_url = models.URLField(
        max_length=500,
        blank=True,
        default="",
        help_text="ML service root e.g. http://<ml-server-ip>:8100",
    )
    auth_token = EncryptedCharField(
        max_length=255,
        blank=True,
        default="",
        help_text="DRF Token for remote Django (django mode). Unused for ml mode.",
    )
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True, default="")
    site = models.ForeignKey(
        "cameras.Site",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="ml_servers",
        help_text="Optional site this ML node primarily serves (e.g. D.I. Khan).",
    )
    gpu = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text="GPU display label e.g. GPU 0 · RTX A6000 (auto-filled from ML /health).",
    )
    gpu_device = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="CUDA device index assigned for this ML node (0, 1, …).",
    )
    max_cameras = models.PositiveIntegerField(
        default=25,
        help_text="Soft capacity limit for distribution UI and auto-balance.",
    )
    cached_cameras = models.JSONField(blank=True, default=list)
    cameras_fetched_at = models.DateTimeField(blank=True, null=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_health = models.CharField(max_length=32, blank=True, default="")
    last_error = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="remote_servers_created",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ops_central_remote_server"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.connection_mode})"

    def normalized_base_url(self) -> str:
        return (self.base_url or "").rstrip("/")

    def resolved_ml_base_url(self) -> str:
        from .utils import ensure_ml_url

        explicit = (self.ml_base_url or "").strip().rstrip("/")
        if explicit:
            return ensure_ml_url(explicit)
        base = self.normalized_base_url()
        if not base:
            return ""
        return ensure_ml_url(base)

    def is_ml_mode(self) -> bool:
        return (self.connection_mode or ConnectionMode.ML) == ConnectionMode.ML

    @property
    def assigned_camera_count(self) -> int:
        return self.assigned_cameras.filter(is_active=True).count()

class GpuLoadAlertKind(models.TextChoices):
    OFFLOADED = "offloaded", "Cameras removed from GPU (overload)"
    PINNED_OVER_CAPACITY = "pinned_over_capacity", "Pinned cameras exceed GPU capacity"
    EVICTED_FOR_PINNED = "evicted_for_pinned", "Camera removed to make room for a pinned camera"
    FOREIGN_MEMORY = "foreign_memory", "GPU memory used by other programs"
    MOVED = "moved", "Cameras moved to another GPU (load balancing)"
    FAILOVER = "failover", "Cameras moved off a server that stopped answering"


class GpuLoadAlert(models.Model):
    """One notification for admins each time the GPU load guard acts on an ML server."""

    server = models.ForeignKey(
        RemoteServer, null=True, blank=True, on_delete=models.SET_NULL, related_name="gpu_load_alerts"
    )
    server_name = models.CharField(max_length=150, blank=True, default="")
    kind = models.CharField(max_length=32, choices=GpuLoadAlertKind.choices, default=GpuLoadAlertKind.OFFLOADED)
    reason = models.CharField(max_length=300, blank=True, default="")
    camera_ids = models.JSONField(blank=True, default=list)
    camera_labels = models.JSONField(blank=True, default=list)
    metrics = models.JSONField(blank=True, default=dict, help_text="GPU/RAM numbers seen when the guard acted.")
    max_cameras_before = models.PositiveIntegerField(null=True, blank=True)
    max_cameras_after = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "ops_central_gpu_load_alert"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.server_name or self.server_id}: {self.kind} ({len(self.camera_ids or [])} cams)"


class CameraGpuEventAction(models.TextChoices):
    OFFLOADED = "offloaded", "Removed from GPU"
    EVICTED = "evicted", "Removed for a pinned camera"
    RESTORED = "restored", "Put back on GPU"
    ASSIGNED = "assigned", "Assigned to server"
    MOVED = "moved", "Moved to another server"
    UNASSIGNED = "unassigned", "Unassigned"
    PINNED = "pinned", "Pinned"
    UNPINNED = "unpinned", "Unpinned"


class CameraGpuEventTrigger(models.TextChoices):
    GUARD_LIMIT = "guard_limit", "GPU guard: over camera limit"
    GUARD_OVERLOAD = "guard_overload", "GPU guard: overload measured"
    GUARD_CRASH = "guard_crash", "GPU guard: server stopped answering while overloaded"
    GUARD_BALANCE = "guard_balance", "GPU guard: load balancing between GPUs"
    GUARD_FAILOVER = "guard_failover", "GPU guard: server stopped answering"
    PINNED_CAMERA = "pinned_camera", "Room made for a pinned camera"
    ADMIN = "admin", "Admin action"
    AUTO_DISTRIBUTE = "auto_distribute", "Auto-distribute"
    BACKFILL = "backfill", "Recorded before history existed"


class CameraGpuEvent(models.Model):
    """Permanent history of every change to which ML server / GPU runs a camera.

    Names, GPU label and numbers are copied at the time of the event so the history stays
    readable after a camera or server is renamed or deleted.
    """

    camera = models.ForeignKey(
        "cameras.Camera", null=True, blank=True, on_delete=models.SET_NULL, related_name="gpu_events"
    )
    camera_label = models.CharField(max_length=200, blank=True, default="")
    camera_code = models.CharField(max_length=32, blank=True, default="")
    server = models.ForeignKey(
        RemoteServer, null=True, blank=True, on_delete=models.SET_NULL, related_name="camera_gpu_events"
    )
    server_name = models.CharField(max_length=150, blank=True, default="")
    gpu_label = models.CharField(max_length=128, blank=True, default="")
    gpu_device = models.PositiveSmallIntegerField(null=True, blank=True)
    # For moves: the other server involved (where it came from / went to).
    other_server = models.ForeignKey(
        RemoteServer, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    other_server_name = models.CharField(max_length=150, blank=True, default="")
    action = models.CharField(max_length=16, choices=CameraGpuEventAction.choices, db_index=True)
    trigger = models.CharField(max_length=24, choices=CameraGpuEventTrigger.choices, default=CameraGpuEventTrigger.ADMIN)
    reason = models.CharField(max_length=300, blank=True, default="")
    metrics = models.JSONField(blank=True, default=dict, help_text="GPU / RAM numbers seen at the time.")
    cameras_on_server = models.PositiveIntegerField(null=True, blank=True, help_text="Server camera count after the event.")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    actor_name = models.CharField(max_length=150, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        db_table = "ops_central_camera_gpu_event"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["server", "-created_at"]),
            models.Index(fields=["camera", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.camera_label} {self.action} @ {self.server_name}"


class AllCitiesCameraPreference(models.Model):
    """Per-user saved camera selection for All Cities Cameras / wall view."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="all_cities_camera_preference",
    )
    selected_camera_keys = models.JSONField(
        blank=True,
        default=list,
        help_text='Camera keys as "server_id:camera_id:code"',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ops_central_all_cities_camera_preference"

    def __str__(self):
        return f"All Cities selection for {self.user_id} ({len(self.selected_camera_keys or [])} cams)"
