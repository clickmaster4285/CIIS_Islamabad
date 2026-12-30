"""New face passes at the access controls, for the pop-ups and desktop notifications.

The browser asks every few seconds with the last ids it has seen. Without them it gets only the
current ids, so opening the app never replays old passes.
"""

from __future__ import annotations

from datetime import timedelta

from django.db.models import Max
from django.utils import timezone
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from users.permissions import can_view_all_staff, get_location_scope, is_global_admin, is_it_superadmin, staff_location_q

from .models import LaneDeviceLog

# A reader that was offline hands over up to two days of passes at once: those are not news.
# The time of a pass comes from the reader's own clock, which can be wrong (32-34 minutes slow on
# site), so "recent" is measured against the newest pass of the same reader, not the server clock.
_OLDEST = timedelta(hours=2)
_FRESH = timedelta(minutes=15)
_LIMIT = 20
# One person trying again and again at a reader is one alert.
_SAME_TRY = timedelta(seconds=30)


class CanSeeAccessPasses(permissions.BasePermission):
    """The people who may already see other employees' attendance."""

    def has_permission(self, request, view):
        return can_view_all_staff(request.user)


def _number(raw) -> int | None:
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return None


def _employee_passes(user, after: int) -> list[dict]:
    from users.models import Attendance, AttendanceSighting, Staff

    rows = AttendanceSighting.objects.filter(
        pk__gt=after, source=AttendanceSighting.SOURCE_ACCESS, seen_at__gte=timezone.now() - _OLDEST
    ).select_related("staff")
    scope = get_location_scope(user)
    if scope and not (is_global_admin(user) or is_it_superadmin(user)):
        rows = rows.filter(staff__in=Staff.objects.filter(staff_location_q(scope)))
    rows = list(rows.order_by("-pk")[:_LIMIT])
    records = {
        (r.staff_id, r.date): r
        for r in Attendance.objects.filter(
            is_deleted=False,
            staff_id__in={row.staff_id for row in rows},
            date__in={timezone.localtime(row.seen_at).date() for row in rows},
        )
    }
    out = []
    for row in rows:
        record = records.get((row.staff_id, timezone.localtime(row.seen_at).date()))
        event = "passed"
        if record is not None and record.check_in == row.seen_at:
            event = "check_in"
        elif record is not None and record.check_out == row.seen_at:
            event = "check_out"
        out.append(
            {
                "key": f"pass-{row.pk}",
                "event": event,
                "name": row.staff.full_name,
                "employee_id": row.staff.employee_id or "",
                "place": row.place,
                "at": row.seen_at,
                "status": (record.status or "") if event == "check_in" else "",
                "image": row.image.url if row.image else "",
            }
        )
    return out


def _unknown_passes(after: int) -> list[dict]:
    """Faces the machine refused (collect_refused_faces), and faces it let through that are not in
    Employees (apply_hikvision_face_events)."""
    rows = LaneDeviceLog.objects.filter(
        pk__gt=after, source="device", level="warning", logged_at__gte=timezone.now() - _OLDEST
    ).select_related("device")
    out = []
    last_try: dict = {}
    for row in sorted(rows.order_by("-pk")[:_LIMIT], key=lambda r: (r.logged_at, r.pk)):
        refused = '"refused": true' in row.detail
        if refused:
            before = last_try.get(row.device_id)
            last_try[row.device_id] = row.logged_at
            if before is not None and row.logged_at - before <= _SAME_TRY:
                continue
        out.append(
            {
                "key": f"log-{row.pk}",
                "event": "refused" if refused else "unknown",
                "name": "Unknown person" if refused else row.message.split(" passed at ")[0],
                "employee_id": "",
                "place": row.device.name,
                "at": row.logged_at,
                "status": "",
                "image": "",
            }
        )
    return out


def _recent_per_reader(passes: list[dict]) -> list[dict]:
    newest: dict = {}
    for p in passes:
        newest[p["place"]] = max(p["at"], newest.get(p["place"], p["at"]))
    return sorted((p for p in passes if p["at"] >= newest[p["place"]] - _FRESH), key=lambda p: p["at"])


class AccessPassFeedView(APIView):
    """GET /api/infra/access-passes/?after_pass=<id>&after_log=<id>"""

    permission_classes = [CanSeeAccessPasses]

    def get(self, request):
        from users.models import AttendanceSighting

        after_pass = _number(request.query_params.get("after_pass"))
        after_log = _number(request.query_params.get("after_log"))
        # Read before the rows: a pass saved in between is then sent next time instead of being lost.
        last_pass = AttendanceSighting.objects.aggregate(m=Max("pk"))["m"] or 0
        last_log = LaneDeviceLog.objects.aggregate(m=Max("pk"))["m"] or 0
        passes: list[dict] = []
        if after_pass is not None and after_log is not None:
            if last_pass > after_pass:
                passes += [p for p in _employee_passes(request.user, after_pass) if int(p["key"][5:]) <= last_pass]
            if last_log > after_log:
                passes += [p for p in _unknown_passes(after_log) if int(p["key"][4:]) <= last_log]
            passes = _recent_per_reader(passes)
        return Response({"last_pass": last_pass, "last_log": last_log, "passes": passes})
