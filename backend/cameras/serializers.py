from rest_framework import serializers

from .models import (
    CAMERA_PURPOSE_OPTIONS,
    DEFAULT_CAMERA_PURPOSES,
    Camera,
    CameraPurpose,
    DetectionEvent,
    Nvr,
    NvrBrand,
    Site,
)


class SiteSerializer(serializers.ModelSerializer):
    nvr_count = serializers.SerializerMethodField()
    camera_count = serializers.SerializerMethodField()

    class Meta:
        model = Site
        fields = [
            "id",
            "code",
            "name",
            "description",
            "is_active",
            "nvr_count",
            "camera_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at", "nvr_count", "camera_count"]

    # SiteViewSet annotates _nvr_count / _camera_count; the queries are a fallback for other callers.
    def get_nvr_count(self, obj: Site) -> int:
        annotated = getattr(obj, "_nvr_count", None)
        if annotated is not None:
            return annotated
        return obj.nvrs.filter(is_active=True).count()

    def get_camera_count(self, obj: Site) -> int:
        annotated = getattr(obj, "_camera_count", None)
        if annotated is not None:
            return annotated
        return Camera.objects.filter(nvr__site=obj, is_active=True).count()


class NvrSerializer(serializers.ModelSerializer):
    site_code = serializers.CharField(source="site.code", read_only=True)
    site_name = serializers.CharField(source="site.name", read_only=True)
    brand_label = serializers.CharField(source="get_brand_display", read_only=True)
    password_set = serializers.SerializerMethodField()
    camera_count = serializers.SerializerMethodField()

    class Meta:
        model = Nvr
        fields = [
            "id",
            "site",
            "site_code",
            "site_name",
            "name",
            "ip_address",
            "port",
            "http_port",
            "username",
            "password",
            "password_set",
            "brand",
            "brand_label",
            "stream_path_template",
            "is_active",
            "camera_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at", "site_code", "site_name", "brand_label", "camera_count"]
        extra_kwargs = {"password": {"write_only": True, "required": False, "allow_blank": True}}

    def get_password_set(self, obj: Nvr) -> bool:
        return bool(obj.password)

    def get_camera_count(self, obj: Nvr) -> int:
        annotated = getattr(obj, "_camera_count", None)
        if annotated is not None:
            return annotated
        return obj.cameras.filter(is_active=True).count()

    def validate_ip_address(self, value: str) -> str:
        from .access import validate_nvr_host

        try:
            return validate_nvr_host(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from None

    def validate_stream_path_template(self, value: str) -> str:
        from .rtsp_utils import validate_stream_path_template

        try:
            return validate_stream_path_template(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data.pop("password", None)
        return data

    def update(self, instance, validated_data):
        if validated_data.get("password") == "":
            validated_data.pop("password")
        return super().update(instance, validated_data)


class CameraSerializer(serializers.ModelSerializer):
    ml_enabled = serializers.BooleanField(read_only=True)
    is_rtsp = serializers.BooleanField(read_only=True)
    ml_stream_key = serializers.CharField(source="stream_key", read_only=True)
    ml_live_stream_url = serializers.SerializerMethodField()
    raw_stream_url = serializers.SerializerMethodField()
    purpose_label = serializers.SerializerMethodField()
    purpose_labels = serializers.SerializerMethodField()
    site_code = serializers.CharField(source="nvr.site.code", read_only=True)
    site_name = serializers.CharField(source="nvr.site.name", read_only=True)
    nvr_name = serializers.CharField(source="nvr.name", read_only=True)
    nvr_ip = serializers.CharField(source="nvr.ip_address", read_only=True)
    channel_label = serializers.SerializerMethodField()
    display_label = serializers.SerializerMethodField()
    ml_server_name = serializers.SerializerMethodField()
    gpu_offloaded_from_name = serializers.SerializerMethodField()

    class Meta:
        model = Camera
        fields = [
            "id",
            "code",
            "name",
            "display_label",
            "nvr",
            "channel",
            "channel_label",
            "site_code",
            "site_name",
            "nvr_name",
            "nvr_ip",
            "device_ip",
            "location",
            "zone",
            "purpose",
            "purposes",
            "purpose_label",
            "purpose_labels",
            "status",
            "passage_role",
            "is_active",
            "health_roi",
            "ml_enabled",
            "is_rtsp",
            "ml_stream_key",
            "ml_live_stream_url",
            "raw_stream_url",
            "ml_server",
            "ml_server_name",
            "gpu_pinned",
            "gpu_offloaded_from",
            "gpu_offloaded_from_name",
            "gpu_offloaded_at",
            "gpu_offload_reason",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "code",
            "display_label",
            "location",
            "created_at",
            "updated_at",
            "ml_enabled",
            "is_rtsp",
            "ml_stream_key",
            "purpose_label",
            "purpose_labels",
            "ml_server",
            "ml_server_name",
            # GPU load guard state: changed only via POST /api/ops/distribution/pin/ and the guard.
            "gpu_pinned",
            "gpu_offloaded_from",
            "gpu_offloaded_from_name",
            "gpu_offloaded_at",
            "gpu_offload_reason",
        ]

    def get_channel_label(self, obj: Camera) -> str:
        return f"Ch {obj.channel}"

    def get_display_label(self, obj: Camera) -> str:
        return obj.display_label

    def get_purpose_label(self, obj: Camera) -> str:
        return obj.purpose_label

    def get_purpose_labels(self, obj: Camera) -> list[str]:
        return obj.purpose_labels()

    def get_gpu_offloaded_from_name(self, obj: Camera) -> str:
        if obj.gpu_offloaded_from_id and obj.gpu_offloaded_from:
            return obj.gpu_offloaded_from.name
        return ""

    def get_ml_server_name(self, obj: Camera) -> str:
        if obj.ml_server_id and obj.ml_server:
            return obj.ml_server.name
        return ""

    def get_ml_live_stream_url(self, obj: Camera) -> str:
        from ml.client import ml_assigned_mjpeg_public_url

        return ml_assigned_mjpeg_public_url(obj, kind="live")

    def get_raw_stream_url(self, obj: Camera) -> str:
        from ml.client import ml_assigned_mjpeg_public_url

        return ml_assigned_mjpeg_public_url(obj, kind="raw")


class CameraWriteSerializer(serializers.ModelSerializer):
    purposes = serializers.ListField(
        child=serializers.ChoiceField(choices=CameraPurpose.choices),
        allow_empty=False,
        required=False,
    )
    purpose = serializers.ChoiceField(choices=CameraPurpose.choices, required=False)

    class Meta:
        model = Camera
        fields = ["name", "nvr", "channel", "zone", "purpose", "purposes", "status", "passage_role", "is_active", "health_roi"]

    def validate_channel(self, value: int) -> int:
        if value < 1:
            raise serializers.ValidationError("Channel must be at least 1.")
        return value

    def validate(self, attrs):
        nvr = attrs.get("nvr") or (self.instance.nvr if self.instance else None)
        channel = attrs.get("channel") or (self.instance.channel if self.instance else None)
        if nvr and channel:
            qs = Camera.objects.filter(nvr=nvr, channel=channel)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    {"channel": f"Channel {channel} already exists on this NVR."}
                )
            moved = self.instance is None or self.instance.nvr_id != nvr.pk or self.instance.channel != channel
            if moved:
                self._check_same_camera_not_added(nvr, channel, attrs)

        purposes = attrs.get("purposes")
        purpose = attrs.get("purpose")
        if purposes is not None:
            attrs["purposes"] = Camera.normalize_purposes(purposes)
            attrs["purpose"] = attrs["purposes"][0]
        elif purpose:
            attrs["purposes"] = Camera.normalize_purposes([purpose])
            attrs["purpose"] = attrs["purposes"][0]
        elif not self.instance:
            attrs["purposes"] = list(DEFAULT_CAMERA_PURPOSES)
            attrs["purpose"] = attrs["purposes"][0]
        return attrs


    def _check_same_camera_not_added(self, nvr, channel, attrs) -> None:
        """Reject a channel whose camera (by IP, read from the NVR) is already saved."""
        from .nvr_discovery import (
            backfill_device_ips,
            channel_device_ips,
            duplicate_message,
            find_camera_by_device_ip,
        )

        ip = channel_device_ips(nvr).get(int(channel), "")
        attrs["device_ip"] = ip
        if not ip:
            return  # NVR can't be read right now — nothing to compare against
        backfill_device_ips()
        other = find_camera_by_device_ip(ip, exclude_pk=self.instance.pk if self.instance else None)
        if other is not None:
            raise serializers.ValidationError({"channel": duplicate_message(ip, other)})


class BulkCameraCreateSerializer(serializers.Serializer):
    channel_count = serializers.IntegerField(min_value=1, max_value=64)
    name_prefix = serializers.CharField(max_length=80, required=False, default="Camera")
    zone = serializers.CharField(max_length=64, required=False, allow_blank=True, default="")
    purposes = serializers.ListField(
        child=serializers.ChoiceField(choices=CameraPurpose.choices),
        allow_empty=False,
        required=False,
    )
    purpose = serializers.ChoiceField(choices=CameraPurpose.choices, required=False)

    def validate(self, attrs):
        purposes = attrs.get("purposes")
        purpose = attrs.get("purpose")
        if purposes is not None:
            attrs["purposes"] = Camera.normalize_purposes(purposes)
        elif purpose:
            attrs["purposes"] = Camera.normalize_purposes([purpose])
        else:
            attrs["purposes"] = list(DEFAULT_CAMERA_PURPOSES)
        attrs["purpose"] = attrs["purposes"][0]
        return attrs


def purpose_options():
    return [{"value": c.value, "label": c.label} for c in CAMERA_PURPOSE_OPTIONS]


def nvr_brand_options():
    return [{"value": c.value, "label": c.label} for c in NvrBrand]


class DetectionEventSerializer(serializers.ModelSerializer):
    camera_code = serializers.CharField(source="camera.code", read_only=True)
    name = serializers.CharField(source="camera.name", read_only=True)
    site_code = serializers.CharField(source="camera.nvr.site.code", read_only=True)
    site_name = serializers.CharField(source="camera.nvr.site.name", read_only=True)
    nvr_name = serializers.CharField(source="camera.nvr.name", read_only=True)
    nvr_ip = serializers.CharField(source="camera.nvr.ip_address", read_only=True)
    channel = serializers.IntegerField(source="camera.channel", read_only=True)
    zone = serializers.CharField(source="camera.zone", read_only=True)
    purpose = serializers.CharField(source="camera.purpose", read_only=True)
    purpose_label = serializers.SerializerMethodField()
    clip_url = serializers.SerializerMethodField()
    video_url = serializers.SerializerMethodField()

    class Meta:
        model = DetectionEvent
        fields = [
            "id",
            "camera",
            "camera_code",
            "name",
            "site_code",
            "site_name",
            "nvr_name",
            "nvr_ip",
            "channel",
            "zone",
            "purpose",
            "purpose_label",
            "class_name",
            "label",
            "employee_name",
            "personal_number",
            "person_qr",
            "confidence",
            "bbox",
            "infer_frame_width",
            "infer_frame_height",
            "is_alert",
            "clip_status",
            "clip_url",
            "video_url",
            "created_at",
            "location_code",
        ]

    def get_purpose_label(self, obj: DetectionEvent) -> str:
        # HQ copies of city events have no camera.
        return obj.camera.purpose_label if obj.camera_id else ""

    def to_representation(self, instance: DetectionEvent):
        data = super().to_representation(instance)
        if instance.camera_id is None and instance.source_camera_id:
            from city_sync.city_cameras import cache_for, city_camera

            cam = city_camera(instance.location_code, instance.source_camera_id, cache_for(self.context))
            if cam is not None:
                data.update(
                    camera_code=cam.code,
                    name=cam.name,
                    zone=cam.zone,
                    channel=cam.channel,
                    site_code=cam.site_code,
                    site_name=cam.site_name,
                )
        return data

    def get_clip_url(self, obj: DetectionEvent) -> str:
        if not obj.clip:
            return ""
        return obj.clip.url

    def get_video_url(self, obj: DetectionEvent) -> str:
        if not obj.video:
            return ""
        return obj.video.url
