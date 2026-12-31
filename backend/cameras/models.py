import uuid

from django.db import models

from config.field_crypto import EncryptedCharField


class CameraPurpose(models.TextChoices):
    """What the CCTV AI does on a camera. Multi-select = union.

    The AI only does person tracking, face recognition (known / unknown), attendance and
    mobile-phone detection (phones + people using a phone).
    """

    FACE_RECOGNITION = "face_recognition", "Face Recognition"
    ATTENDANCE = "attendance", "Attendance Check-in"
    PHONE_DETECTION = "phone_detection", "Mobile Phone Detection"
    # Legacy codes: still accepted from older clients / rows, but normalize_purposes()
    # maps them to face_recognition or drops them (their models were removed).
    GENERAL_OBJECTS = "general_objects", "General Objects (removed)"
    CUSTOM_OBJECTS = "custom_objects", "Custom Objects (removed)"
    SMOKE_FIRE = "smoke_fire", "Fire & Smoke (removed)"
    WEAPON = "weapon", "Weapon Detection (removed)"
    ANPR = "anpr", "ANPR / License Plates (removed)"
    OBJECT_DETECTION = "object_detection", "General Objects (removed)"
    SURVEILLANCE = "surveillance", "General Objects (removed)"
    ZONE_MONITORING = "zone_monitoring", "General Objects (removed)"
    THERMAL = "thermal", "Fire & Smoke (removed)"


# Map old purpose codes → current codes (anything not here and not an option is dropped:
# custom_objects, smoke_fire, thermal, weapon, anpr)
PURPOSE_ALIASES: dict[str, str] = {
    "general_objects": CameraPurpose.FACE_RECOGNITION,
    "object_detection": CameraPurpose.FACE_RECOGNITION,
    "surveillance": CameraPurpose.FACE_RECOGNITION,
    "zone_monitoring": CameraPurpose.FACE_RECOGNITION,
}

# Purposes exposed in the camera UI
CAMERA_PURPOSE_OPTIONS: tuple[CameraPurpose, ...] = (
    CameraPurpose.FACE_RECOGNITION,
    CameraPurpose.ATTENDANCE,
    CameraPurpose.PHONE_DETECTION,
)

DEFAULT_CAMERA_PURPOSES: list[str] = [CameraPurpose.FACE_RECOGNITION]


class CameraType(models.TextChoices):
    PTZ = "PTZ", "PTZ"
    FIXED = "Fixed", "Fixed"
    THERMAL = "Thermal", "Thermal"
    THREE_SIXTY = "360", "360°"


class CameraStatus(models.TextChoices):
    ONLINE = "Online", "Online"
    OFFLINE = "Offline", "Offline"


class NvrBrand(models.TextChoices):
    HIKVISION = "hikvision", "Hikvision"
    DAHUA = "dahua", "Dahua"
    UNIVIEW = "uniview", "Uniview"
    GENERIC = "generic", "Generic RTSP"


class Site(models.Model):
    """Physical location (city, branch, facility)."""

    code = models.CharField(max_length=64, unique=True, help_text="Short code e.g. PESHAWAR")
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "cameras_site"
        ordering = ["name"]

    def __str__(self):
        return f"{self.code} — {self.name}"


class Nvr(models.Model):
    """Network Video Recorder — credentials stored here only."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="nvrs")
    name = models.CharField(max_length=150)
    ip_address = models.CharField(max_length=45)
    port = models.PositiveIntegerField(default=554)
    http_port = models.PositiveIntegerField(
        default=80,
        help_text="NVR web/API port (ISAPI / Dahua CGI) used to discover camera channels.",
    )
    username = models.CharField(max_length=64, default="admin")
    password = EncryptedCharField(max_length=128, blank=True, default="")
    brand = models.CharField(max_length=32, choices=NvrBrand.choices, default=NvrBrand.HIKVISION)
    stream_path_template = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Optional path template with {channel}, e.g. /Streaming/Channels/{channel}",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "cameras_nvrdevice"
        ordering = ["site__name", "name"]
        verbose_name = "NVR"
        verbose_name_plural = "NVRs"

    def __str__(self):
        return f"{self.name} @ {self.ip_address}"


class Camera(models.Model):
    """Camera channel on an NVR — no credentials or RTSP URLs stored."""

    nvr = models.ForeignKey(Nvr, on_delete=models.CASCADE, related_name="cameras")
    channel = models.PositiveSmallIntegerField(
        db_column="rtsp_channel",
        help_text="NVR channel number (1–32+, or Hikvision stream ID e.g. 101)",
    )
    code = models.CharField(max_length=32, unique=True, blank=True)
    name = models.CharField(max_length=150, help_text="User-defined label e.g. Main Gate")
    location = models.CharField(max_length=64, help_text="Denormalized site code")
    zone = models.CharField(max_length=64, blank=True, default="")
    camera_type = models.CharField(max_length=16, choices=CameraType.choices, default=CameraType.FIXED)
    purpose = models.CharField(
        max_length=32,
        choices=CameraPurpose.choices,
        default=CameraPurpose.FACE_RECOGNITION,
        help_text="Primary AI purpose (first entry of purposes).",
    )
    purposes = models.JSONField(
        default=list,
        blank=True,
        help_text="AI purposes enabled on this camera (multiple models allowed).",
    )
    device_ip = models.CharField(
        max_length=45,
        blank=True,
        default="",
        db_index=True,
        help_text="IP of the camera behind this NVR channel (read from the NVR). "
        "One physical camera may be added only once, even when several NVRs record it.",
    )
    resolution = models.CharField(max_length=32, blank=True, default="3840x2160")
    frame_rate = models.CharField(max_length=8, blank=True, default="25")
    status = models.CharField(max_length=16, choices=CameraStatus.choices, default=CameraStatus.ONLINE)
    passage_role = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="Optional passage role for camera routing and grouping.",
    )
    recording = models.BooleanField(default=True)
    storage_path = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=True)
    ml_server = models.ForeignKey(
        "ops_central.RemoteServer",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assigned_cameras",
        help_text="ML node that should run this camera (set by IT Super Admin).",
    )
    # ——— GPU load guard (ops_central.gpu_guard) ———
    gpu_pinned = models.BooleanField(
        default=False,
        help_text="Important camera: never removed from its GPU when the ML server is overloaded.",
    )
    gpu_pinned_by = models.ForeignKey(
        "users.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    gpu_pinned_at = models.DateTimeField(null=True, blank=True)
    gpu_offloaded_from = models.ForeignKey(
        "ops_central.RemoteServer",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="offloaded_cameras",
        help_text="ML server this camera was removed from by the GPU load guard (detections stopped).",
    )
    gpu_offloaded_at = models.DateTimeField(null=True, blank=True)
    gpu_offload_reason = models.CharField(max_length=200, blank=True, default="")
    health_roi = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text="Optional health/visibility ROI: {x1,y1,x2,y2} normalized 0–1 or pixels.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["nvr__site__name", "nvr__name", "channel"]
        unique_together = [("nvr", "channel")]

    def __str__(self):
        return f"{self.code or self.pk} — {self.name} (Ch {self.channel})"

    @staticmethod
    def normalize_purposes(values) -> list[str]:
        """Dedupe, alias legacy codes, and validate; always return at least one model."""
        allowed = {c.value for c in CAMERA_PURPOSE_OPTIONS}
        out: list[str] = []
        for raw in values or []:
            code = str(raw or "").strip().lower()
            code = PURPOSE_ALIASES.get(code, code)
            if code in allowed and code not in out:
                out.append(code)
        if not out:
            out = list(DEFAULT_CAMERA_PURPOSES)
        return out

    def purpose_list(self) -> list[str]:
        values = self.purposes if isinstance(self.purposes, list) else []
        normalized = self.normalize_purposes(values)
        if self.purpose and self.purpose not in normalized:
            # Legacy rows may only have the single purpose column filled
            return self.normalize_purposes([self.purpose, *normalized])
        return normalized

    def has_purpose(self, code: str) -> bool:
        return str(code or "").strip().lower() in self.purpose_list()

    def purpose_labels(self) -> list[str]:
        label_map = {c.value: c.label for c in CameraPurpose}
        return [label_map.get(p, p) for p in self.purpose_list()]

    @property
    def purpose_label(self) -> str:
        return " · ".join(self.purpose_labels())

    @property
    def ml_enabled(self) -> bool:
        return self.is_active

    @property
    def stream_key(self) -> str:
        return f"cam-{self.pk}"

    @property
    def display_label(self) -> str:
        """Human-readable location label; does not replace code or cam-{id}."""
        site = ""
        nvr_name = ""
        if self.nvr_id:
            try:
                site = (self.nvr.site.code or self.nvr.site.name or "").strip()
                nvr_name = (self.nvr.name or "").strip()
            except Exception:
                site = (self.location or "").strip()
        else:
            site = (self.location or "").strip()
        parts = [p for p in (site, nvr_name, f"Ch {self.channel}") if p]
        return " · ".join(parts) if parts else (self.name or self.code or f"cam-{self.pk}")

    def effective_stream_url(self) -> str:
        """Main-stream RTSP URL (not substream). Used for ML registration."""
        from .rtsp_utils import build_rtsp_url_from_nvr

        return build_rtsp_url_from_nvr(self.nvr, self.channel)

    @property
    def is_rtsp(self) -> bool:
        return bool(self.nvr_id)

    def save(self, *args, **kwargs):
        if self.nvr_id and not self.location:
            self.location = self.nvr.site.code
        # Keep purposes list + primary purpose column in sync
        normalized = self.normalize_purposes(
            self.purposes if isinstance(self.purposes, list) and self.purposes else [self.purpose]
        )
        self.purposes = normalized
        self.purpose = normalized[0]
        is_new = self.pk is None
        super().save(*args, **kwargs)
        if is_new and not self.code:
            self.code = f"CAM-{self.pk:04d}"
            super().save(update_fields=["code"])


class ClipStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    RECORDING = "recording", "Recording"
    READY = "ready", "Ready"
    FAILED = "failed", "Failed"
    SKIPPED = "skipped", "Skipped"


class DetectionEvent(models.Model):
    # Empty only on HQ copies of city events (city cameras are not on HQ).
    camera = models.ForeignKey(
        Camera, on_delete=models.CASCADE, related_name="detection_events", null=True, blank=True
    )
    # HQ copies of city events: the city's camera id (name via city_sync.CityCamera).
    source_camera_id = models.PositiveIntegerField(null=True, blank=True)
    class_name = models.CharField(max_length=80)
    label = models.CharField(max_length=120)
    employee_name = models.CharField(
        max_length=150,
        blank=True,
        default="",
        help_text="Recognized staff name when a person/face is identified; empty for other objects.",
    )
    personal_number = models.CharField(
        max_length=50,
        blank=True,
        default="",
        help_text="Recognized staff personal number when a person/face is identified.",
    )
    confidence = models.FloatField()
    bbox = models.JSONField(default=list)
    infer_frame_width = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Frame width the bbox was measured in (ML infer / scaled RTSP).",
    )
    infer_frame_height = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Frame height the bbox was measured in (ML infer / scaled RTSP).",
    )
    is_alert = models.BooleanField(default=False)
    clip = models.FileField(
        upload_to="detection_clips/%Y/%m/%d/",
        blank=True,
        help_text="JPEG snapshot captured when this detection was saved.",
    )
    clip_status = models.CharField(
        max_length=16,
        choices=ClipStatus.choices,
        default=ClipStatus.PENDING,
    )
    video = models.FileField(
        upload_to="detection_videos/%Y/%m/%d/",
        blank=True,
        null=True,
        help_text="Optional alert video clip attached to this detection event.",
    )
    # Journey / tracking columns (required by DB schema for cross-camera person linking)
    local_track_id = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="ByteTrack ID on this camera frame.",
    )
    person_qr = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="Linked journey person code (P100, U300, V55) when identified.",
    )
    track_event = models.CharField(
        max_length=16,
        blank=True,
        default="detection",
        help_text="Track lifecycle: detection, enter, exit, etc.",
    )
    person_identity_id = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="Optional FK to person_journey.JourneyPerson pk when linked.",
    )
    created_at = models.DateTimeField(auto_now_add=True)


    # City → HQ sync (city_sync)
    entity_id = models.UUIDField(null=True, blank=True, unique=True, db_index=True, editable=False)
    location_code = models.CharField(max_length=64, blank=True, default="", db_index=True)
    version = models.PositiveIntegerField(default=1)
    is_deleted = models.BooleanField(default=False, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        # HQ copies of city events have no camera row.
        if self.camera_id and self.camera is not None:
            cam = self.camera.code or f"cam-{self.camera_id}"
        elif self.source_camera_id:
            cam = f"{self.location_code or 'city'}:cam-{self.source_camera_id}"
        else:
            cam = "no-camera"
        when = f"{self.created_at:%Y-%m-%d %H:%M}" if self.created_at else "unsaved"
        return f"{cam} {self.label} @ {when}"


class CameraOfflineAlert(models.Model):
    """
    One row per offline episode of a camera (opened when its ML stream stops, closed when it
    comes back). Admins see open episodes in the header bell and on the camera tile.
    """

    camera = models.ForeignKey(Camera, on_delete=models.CASCADE, related_name="offline_alerts")
    location = models.CharField(max_length=64, blank=True, default="", db_index=True)
    reason = models.CharField(max_length=200, blank=True, default="")
    went_offline_at = models.DateTimeField(db_index=True)
    back_online_at = models.DateTimeField(null=True, blank=True)
    is_open = models.BooleanField(default=True, db_index=True)
    acknowledged_by = models.ForeignKey(
        "users.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-went_offline_at"]
        indexes = [models.Index(fields=["is_open", "-went_offline_at"])]

    def __str__(self) -> str:
        state = "offline" if self.is_open else "recovered"
        return f"{self.camera_id} {state} since {self.went_offline_at:%Y-%m-%d %H:%M}"


class DashboardCameraLayout(models.Model):
    """The camera grid one user set up on the main dashboard."""

    user = models.OneToOneField("users.User", on_delete=models.CASCADE, related_name="dashboard_camera_layout")
    size = models.PositiveSmallIntegerField(default=2, help_text="2 = a 2x2 grid")
    # Camera id or null per tile, row by row. Tiles beyond the current size are kept for a larger grid.
    slots = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"Dashboard cameras of user {self.user_id} ({self.size}x{self.size})"
