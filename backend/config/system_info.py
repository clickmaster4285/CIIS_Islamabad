"""Read-only facts for the System Configuration pages: rules in force and real connection states.

Only what the server really does or knows is reported. The rules come from settings / .env,
so they are shown here, not edited. No address, password or key is returned.
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.contrib.auth.password_validation import get_default_password_validators
from django.utils import timezone
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

MODULE = "System Configuration"
ROLES = {"ADMIN", "IT_SUPERADMIN", "IT_ADMIN", "LOCATION_ADMIN"}


class CanViewSystemInfo(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        return user.role in ROLES or MODULE in (user.allowed_modules or [])


def _state(total: int, working: int) -> str:
    if not total:
        return "none"
    return "ok" if working >= total else ("partial" if working else "problem")


def _connections() -> list[dict]:
    from cameras.models import Camera, CameraStatus, Nvr
    from city_sync.models import HqCityStatus, SyncSite
    from city_sync.views import city_health_state
    from infrastructure_monitoring.models import LaneDevice
    from logs.models import MobileDevice
    from ops_central.models import RemoteServer

    now = timezone.now()
    cameras = Camera.objects.filter(is_active=True)
    cams, online = cameras.count(), cameras.filter(status=CameraStatus.ONLINE).count()
    nvrs = Nvr.objects.filter(is_active=True).count()
    servers = list(RemoteServer.objects.filter(is_active=True))
    servers_up = sum(1 for s in servers if (s.last_health or "").lower() in ("ok", "online", "healthy", "up"))
    lanes = LaneDevice.objects.filter(is_active=True)
    lane_total, lane_ok = lanes.count(), lanes.filter(last_test_ok=True).count()
    phones = MobileDevice.objects.filter(is_active=True, is_revoked=False)
    phone_total = phones.count()
    phones_recent = phones.filter(last_seen_at__gte=now - timedelta(hours=24)).count()
    codes = list(SyncSite.objects.filter(is_paused=False).values_list("location_code", flat=True))
    cities_up = sum(
        1 for st in HqCityStatus.objects.filter(location_code__in=codes) if city_health_state(st, now)[0] == "ONLINE"
    )
    return [
        {
            "key": "nvr",
            "state": _state(cams, online),
            "summary": f"{nvrs} recorder(s), {online} of {cams} camera(s) marked online",
        },
        {
            "key": "ai",
            "state": _state(len(servers), servers_up),
            "summary": f"{servers_up} of {len(servers)} AI server(s) answered the last check",
        },
        {
            "key": "cities",
            "state": _state(len(codes), cities_up),
            "summary": f"{cities_up} of {len(codes)} city server(s) online",
        },
        {
            "key": "lane",
            "state": _state(lane_total, lane_ok),
            "summary": f"{lane_ok} of {lane_total} device(s) passed the last test",
        },
        {
            "key": "phones",
            # Phones come and go; not being seen today is not a fault.
            "state": "ok" if phones_recent else ("idle" if phone_total else "none"),
            "summary": f"{phone_total} registered phone(s), {phones_recent} seen in the last 24 hours",
        },
    ]


def _security(is_admin: bool) -> dict:
    from users.models import User

    lengths = [v.min_length for v in get_default_password_validators() if hasattr(v, "min_length")]
    data = {
        "password_min_length": max(lengths, default=0),
        "session_hours": settings.TOKEN_TTL_HOURS,
        "ip_max_failures": settings.LOGIN_MAX_FAILURES,
        "account_max_failures": settings.LOGIN_MAX_FAILURES_TOTAL,
        "window_minutes": settings.LOGIN_LOCKOUT_MINUTES,
        "activity_log_days": settings.ACTIVITY_LOG_RETENTION_DAYS,
    }
    if is_admin:  # the account counts are only the Super Admin's business
        users = User.objects.filter(is_active=True, is_deleted=False)
        data["overview"] = {
            "users": users.count(),
            "admins": users.filter(role__in=("ADMIN", "IT_SUPERADMIN")).count(),
        }
    return data


class SystemInfoAPIView(APIView):
    """GET /api/system-info/"""

    permission_classes = [CanViewSystemInfo]

    def get(self, request):
        from city_sync.identity import is_hq, location_code
        from users.permissions import is_global_admin

        return Response(
            {
                "server": {
                    "location_code": location_code(),
                    "is_head_office": is_hq(),
                    "time": timezone.now(),
                    "timezone": settings.TIME_ZONE,
                },
                "retention": {
                    "activity_log_days": settings.ACTIVITY_LOG_RETENTION_DAYS,
                    "motion_clip_days": settings.MOTION_CLIP_RETENTION_DAYS,
                    "danger_clip_days": settings.MOTION_CLIP_DANGER_RETENTION_DAYS,
                },
                "security": _security(is_global_admin(request.user)),
                "connections": _connections(),
            }
        )
