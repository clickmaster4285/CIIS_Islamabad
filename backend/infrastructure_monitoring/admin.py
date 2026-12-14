from django import forms
from django.contrib import admin

from .models import (
    InfraAlert,
    InfraAlertRule,
    InfraDevice,
    InfraEvent,
    InfraNvrLog,
    InfraServerLog,
    InfraSite,
    LaneAlarm,
    LaneDevice,
)


@admin.register(InfraSite)
class InfraSiteAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "location", "is_active", "updated_at")
    list_filter = ("is_active", "location")
    search_fields = ("code", "name")


class InfraDeviceAdminForm(forms.ModelForm):
    """Password is write-only here: never rendered back, blank keeps the stored one."""

    password = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False),
        help_text="Leave blank to keep the current password.",
    )

    class Meta:
        model = InfraDevice
        fields = "__all__"

    def clean_password(self):
        value = self.cleaned_data.get("password") or ""
        if not value and self.instance and self.instance.pk:
            return self.instance.password
        return value


@admin.register(InfraDevice)
class InfraDeviceAdmin(admin.ModelAdmin):
    form = InfraDeviceAdminForm
    list_display = (
        "name",
        "device_type",
        "ip_address",
        "primary_protocol",
        "status",
        "is_active",
        "site",
    )
    list_filter = ("device_type", "status", "primary_protocol", "is_active")
    search_fields = ("name", "manufacturer", "model_number", "ip_address", "serial_number")
    raw_id_fields = ("site",)


@admin.register(InfraAlertRule)
class InfraAlertRuleAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "device_type",
        "metric_key",
        "operator",
        "threshold_value",
        "severity",
        "is_active",
    )
    list_filter = ("device_type", "severity", "is_active")


@admin.register(InfraAlert)
class InfraAlertAdmin(admin.ModelAdmin):
    list_display = ("title", "severity", "device", "resolved", "acknowledged", "last_detected")
    list_filter = ("severity", "resolved", "acknowledged")
    search_fields = ("title", "message")


@admin.register(InfraEvent)
class InfraEventAdmin(admin.ModelAdmin):
    list_display = ("event_type", "title", "device", "actor", "created_at")
    list_filter = ("event_type",)
    search_fields = ("title", "message", "actor")


@admin.register(InfraNvrLog)
class InfraNvrLogAdmin(admin.ModelAdmin):
    list_display = (
        "log_time",
        "device",
        "major_type",
        "subtype",
        "channel_no",
        "local_remote_user",
        "remote_host_ip",
    )
    list_filter = ("major_type",)
    search_fields = ("subtype", "description", "channel_no", "remote_host_ip")
    raw_id_fields = ("device",)


@admin.register(InfraServerLog)
class InfraServerLogAdmin(admin.ModelAdmin):
    list_display = (
        "log_time",
        "device",
        "category",
        "level",
        "source",
        "event_id",
        "user",
        "remote_host",
    )
    list_filter = ("category", "level")
    search_fields = ("message", "source", "event_id", "user", "remote_host")
    raw_id_fields = ("device",)


class LaneDeviceAdminForm(forms.ModelForm):
    password = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False),
        help_text="Leave blank to keep the current password.",
    )

    class Meta:
        model = LaneDevice
        fields = "__all__"

    def clean_password(self):
        value = self.cleaned_data.get("password") or ""
        if not value and self.instance and self.instance.pk:
            return self.instance.password
        return value


@admin.register(LaneDevice)
class LaneDeviceAdmin(admin.ModelAdmin):
    form = LaneDeviceAdminForm
    list_display = ("name", "role", "ip_address", "port", "is_active", "last_test_ok")
    readonly_fields = (
        "last_test_at",
        "last_test_message",
        "device_summary",
        "last_face_sync_at",
        "last_face_sync_message",
        "last_alarm_check_at",
        "last_alarm_check_message",
    )


@admin.register(LaneAlarm)
class LaneAlarmAdmin(admin.ModelAdmin):
    list_display = ("alarmed_at", "device", "reason")
    raw_id_fields = ("device",)
