"""IT Super Admin endpoints for lane machines. Any number of each kind can be added."""

from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .lane_devices import (
    check_walkthrough_alarm,
    record_lane_log,
    refresh_device_logs,
    seed_lane_log,
    send_enrolled_faces,
    test_device,
)
from .models import LANE_ROLE_DEFAULTS, LaneAlarm, LaneAttendanceUse, LaneDevice, LaneDeviceLog, LaneRole
from .permissions import IsInfraAdmin

_FACE_ROLES = {LaneRole.FACE_ENTRY, LaneRole.TURNSTILE_FACE}


def _device_payload(device: LaneDevice) -> dict:
    return {
        "id": device.id,
        "role": device.role,
        "role_label": device.get_role_display(),
        "name": device.name,
        "ip_address": device.ip_address or "",
        "port": device.port or 80,
        "username": device.username or "",
        "has_password": bool(device.password),
        "is_active": device.is_active,
        "attendance_use": device.attendance_use or LaneAttendanceUse.CHECK_IN,
        "attendance_label": device.get_attendance_use_display(),
        "pass_message": device.pass_message,
        "accepts_faces": device.role in _FACE_ROLES,
        "reports_alarms": device.role == LaneRole.WALKTHROUGH,
        "last_test_ok": device.last_test_ok,
        "last_test_at": device.last_test_at,
        "last_test_message": device.last_test_message,
        "device_summary": device.device_summary,
        "last_face_sync_at": device.last_face_sync_at,
        "last_face_sync_message": device.last_face_sync_message,
        "last_alarm_check_at": device.last_alarm_check_at,
        "last_alarm_check_message": device.last_alarm_check_message,
    }


def _alarm_payload(alarm: LaneAlarm) -> dict:
    return {
        "id": alarm.id,
        "device_id": alarm.device_id,
        "role": alarm.device.role,
        "device_name": alarm.device.name,
        "alarmed_at": alarm.alarmed_at,
        "reason": alarm.reason,
        "detail": alarm.detail,
    }


def _validation_detail(exc: ValidationError) -> str:
    messages = []
    if getattr(exc, "message_dict", None):
        for field_messages in exc.message_dict.values():
            messages.extend(field_messages)
    else:
        messages.extend(exc.messages)
    return " ".join(str(item) for item in messages) or "Check the IP address and port."


def _apply_fields(device: LaneDevice, data: dict) -> Response | None:
    name = str(data.get("name") or "").strip()
    if name:
        device.name = name[:120]
    elif not device.name:
        device.name = LANE_ROLE_DEFAULTS.get(device.role, "LAN device")
    ip = str(data.get("ip_address") or "").strip()
    device.ip_address = ip or None
    try:
        port = int(data.get("port") or 80)
    except (TypeError, ValueError):
        return Response({"detail": "Port must be a number."}, status=status.HTTP_400_BAD_REQUEST)
    if port < 1 or port > 65535:
        return Response({"detail": "Port must be between 1 and 65535."}, status=status.HTTP_400_BAD_REQUEST)
    device.port = port
    if "username" in data:
        device.username = str(data.get("username") or "").strip()[:128]
    password = data.get("password")
    if password not in (None, ""):
        device.password = str(password)[:256]
    if "is_active" in data:
        device.is_active = bool(data.get("is_active"))
    use = str(data.get("attendance_use") or "").strip()
    if device.role == LaneRole.WALKTHROUGH:
        device.attendance_use = LaneAttendanceUse.NONE
    elif use in LaneAttendanceUse.values and device.role in _FACE_ROLES:
        device.attendance_use = use
    if "pass_message" in data:
        device.pass_message = str(data.get("pass_message") or "").strip()[:300]
    if "role" in data and data.get("role") in LaneRole.values and not device.pk:
        device.role = data["role"]
    try:
        device.full_clean()
    except ValidationError as exc:
        return Response({"detail": _validation_detail(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return None


def _get_device(pk: int) -> LaneDevice | None:
    return LaneDevice.objects.filter(pk=pk).first()


def _log_payload(row: LaneDeviceLog) -> dict:
    return {
        "id": row.id,
        "logged_at": row.logged_at,
        "source": row.source,
        "level": row.level,
        "message": row.message,
        "detail": row.detail,
    }


def _device_logs(device: LaneDevice) -> list[dict]:
    seed_lane_log(device)
    return [_log_payload(row) for row in device.logs.all()[:100]]


def _stored_image(field) -> str:
    if not field:
        return ""
    try:
        return field.url or ""
    except ValueError:
        return ""


def _pass_label(device: LaneDevice) -> str:
    use = device.attendance_use
    if use == LaneAttendanceUse.CHECK_IN:
        return "Check-in"
    if use == LaneAttendanceUse.CHECK_OUT:
        return "Check-out"
    if use == LaneAttendanceUse.PREMISES_ENTRY:
        return "Inside office premises"
    if use == LaneAttendanceUse.PREMISES_EXIT:
        return "Outside office premises"
    return "Picture"


def _device_passes(device: LaneDevice) -> list[dict]:
    """Face scans on this machine, with the picture and that day's attendance."""
    from django.utils import timezone

    from users.models import Attendance, AttendanceSighting

    rows = list(
        AttendanceSighting.objects.filter(fingerprint__startswith=f"access:{device.pk}:")
        .select_related("staff")
        .order_by("-seen_at", "-id")[:80]
    )
    if not rows:
        return []
    staff_ids = {row.staff_id for row in rows}
    dates = {timezone.localtime(row.seen_at).date() for row in rows}
    records = {
        (record.staff_id, record.date): record
        for record in Attendance.objects.filter(is_deleted=False, staff_id__in=staff_ids, date__in=dates)
    }
    label = _pass_label(device)
    passes = []
    for row in rows:
        day = timezone.localtime(row.seen_at).date()
        record = records.get((row.staff_id, day))
        passes.append(
            {
                "id": row.id,
                "staff_name": row.staff.full_name if row.staff_id else "",
                "seen_at": row.seen_at,
                "image": _stored_image(row.image),
                "label": label,
                "check_in": record.check_in if record is not None else None,
                "check_out": record.check_out if record is not None else None,
                "status": record.status if record is not None else "",
            }
        )
    return passes


class LaneDeviceListView(APIView):
    permission_classes = [IsInfraAdmin]

    def get(self, request):
        devices = LaneDevice.objects.all()
        alarms = LaneAlarm.objects.select_related("device").order_by("-alarmed_at", "-id")[:50]
        return Response(
            {
                "devices": [_device_payload(device) for device in devices],
                "alarms": [_alarm_payload(alarm) for alarm in alarms],
            }
        )

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        role = str(data.get("role") or "").strip()
        if role not in LaneRole.values:
            return Response(
                {"detail": "Choose a facial access control, walk-through gate, or turnstile."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        device = LaneDevice(role=role, name="", port=80)
        error = _apply_fields(device, data)
        if error is not None:
            return error
        if device.role == LaneRole.WALKTHROUGH:
            device.attendance_use = LaneAttendanceUse.NONE
        device.save()
        record_lane_log(device, f"Added {device.name}.")
        return Response(_device_payload(device), status=status.HTTP_201_CREATED)


class LaneDeviceDetailView(APIView):
    permission_classes = [IsInfraAdmin]

    def get(self, request, pk):
        device = _get_device(pk)
        if device is None:
            return Response({"detail": "This machine was not found."}, status=status.HTTP_404_NOT_FOUND)
        alarms = LaneAlarm.objects.filter(device=device).select_related("device")[:50]
        return Response(
            {
                "device": _device_payload(device),
                "logs": _device_logs(device),
                "alarms": [_alarm_payload(alarm) for alarm in alarms],
                "passes": _device_passes(device),
            }
        )

    def put(self, request, pk):
        device = _get_device(pk)
        if device is None:
            return Response({"detail": "This machine was not found."}, status=status.HTTP_404_NOT_FOUND)
        data = request.data if isinstance(request.data, dict) else {}
        error = _apply_fields(device, data)
        if error is not None:
            return error
        device.save()
        record_lane_log(device, f"Saved connection for {device.name}.")
        return Response(_device_payload(device))

    def delete(self, request, pk):
        device = _get_device(pk)
        if device is None:
            return Response({"detail": "This machine was not found."}, status=status.HTTP_404_NOT_FOUND)
        device.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class LaneDeviceTestView(APIView):
    permission_classes = [IsInfraAdmin]

    def post(self, request, pk):
        device = _get_device(pk)
        if device is None:
            return Response({"detail": "This machine was not found."}, status=status.HTTP_404_NOT_FOUND)
        result = test_device(device)
        device.refresh_from_db()
        record_lane_log(device, result.get("message") or "Connection check finished.", level="info" if result.get("ok") else "error")
        return Response({**result, "device": _device_payload(device), "logs": _device_logs(device)})


class LaneDeviceAlarmView(APIView):
    permission_classes = [IsInfraAdmin]

    def post(self, request, pk):
        device = _get_device(pk)
        if device is None:
            return Response({"detail": "This machine was not found."}, status=status.HTTP_404_NOT_FOUND)
        result = check_walkthrough_alarm(device)
        record_lane_log(
            device,
            result.get("message") or "Alarm check finished.",
            level="warning" if result.get("alarming") else ("info" if result.get("ok") else "error"),
        )
        alarms = LaneAlarm.objects.select_related("device").order_by("-alarmed_at", "-id")[:50]
        return Response({**result, "alarms": [_alarm_payload(alarm) for alarm in alarms], "logs": _device_logs(device)})


class LaneDeviceSendFacesView(APIView):
    permission_classes = [IsInfraAdmin]

    def post(self, request, pk):
        device = _get_device(pk)
        if device is None:
            return Response({"detail": "This machine was not found."}, status=status.HTTP_404_NOT_FOUND)
        result = send_enrolled_faces(device)
        device.refresh_from_db()
        record_lane_log(device, result.get("message") or "Face send finished.", level="info" if result.get("ok") else "error")
        return Response({**result, "device": _device_payload(device), "logs": _device_logs(device)})


class LaneDeviceLogsView(APIView):
    permission_classes = [IsInfraAdmin]

    def post(self, request, pk):
        device = _get_device(pk)
        if device is None:
            return Response({"detail": "This machine was not found."}, status=status.HTTP_404_NOT_FOUND)
        result = refresh_device_logs(device)
        return Response({**result, "logs": _device_logs(device), "passes": _device_passes(device)})
