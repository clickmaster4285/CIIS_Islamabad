"""GET /api/dashboard/glance/ — live numbers for the dashboard "At a Glance" cards."""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

PEAK_WINDOW_HOURS = 4
ANALYTICS_DAYS = 30


def _hour_label(hour: int) -> str:
    hour %= 24
    suffix = "AM" if hour < 12 else "PM"
    return f"{hour % 12 or 12}{suffix}"


def _peak_hours(entry_times) -> str | None:
    """Busiest PEAK_WINDOW_HOURS-hour window of the day (local time), e.g. "10AM - 2PM"."""
    per_hour = [0] * 24
    for ts in entry_times:
        per_hour[timezone.localtime(ts).hour] += 1
    if not any(per_hour):
        return None
    # Windows stay inside one day (no wrap past midnight)
    best_start = max(
        range(24 - PEAK_WINDOW_HOURS + 1),
        key=lambda h: sum(per_hour[h : h + PEAK_WINDOW_HOURS]),
    )
    return f"{_hour_label(best_start)} - {_hour_label(best_start + PEAK_WINDOW_HOURS)}"


def _warehouse_stats() -> dict:
    from warehouse.models import MemoDistribution, WarehouseStockItem

    return {
        # Stock still held in the warehouse
        "active_operations": WarehouseStockItem.objects.filter(
            is_deleted=False, status__iexact="In Custody"
        ).count(),
        # Distributions started but not finished yet
        "pending_items": MemoDistribution.objects.filter(
            status=MemoDistribution.STATUS_RECORDING
        ).count(),
    }


def _analytics_stats() -> dict:
    from users.models import Attendance

    since = timezone.localdate() - timedelta(days=ANALYTICS_DAYS)
    arrivals = Attendance.objects.filter(is_deleted=False, date__gte=since, check_in__isnull=False)
    total = arrivals.count()
    late = arrivals.filter(status=Attendance.STATUS_LATE).count()
    return {
        "peak_hours": _peak_hours(arrivals.values_list("check_in", flat=True).iterator()),
        "on_time_pct": round(100 * (total - late) / total) if total else None,
        "window_days": ANALYTICS_DAYS,
    }


def _person(row: dict) -> str:
    """One person counts once, whether the row is linked by staff profile or by user."""
    return f"s{row['staff_id']}" if row["staff_id"] else f"u{row['user_id']}"


def _hr_stats() -> dict:
    from users.models import Attendance, LeaveRequest, Staff

    today = timezone.localdate()
    rows = [
        row
        for row in Attendance.objects.filter(
            date=today,
            is_deleted=False,
            status__in=[Attendance.STATUS_PRESENT, Attendance.STATUS_LATE, Attendance.STATUS_HALF_DAY],
        ).values("staff_id", "user_id", "user__staff_profile__id", "status", "check_in", "check_out")
    ]
    for row in rows:
        row["staff_id"] = row["staff_id"] or row["user__staff_profile__id"]
    rows = [row for row in rows if row["staff_id"] or row["user_id"]]
    present = {_person(row) for row in rows}
    employees = set(Staff.objects.filter(is_deleted=False).values_list("pk", flat=True))
    leave = LeaveRequest.objects.filter(is_deleted=False)
    on_leave = {
        pk
        for pk in leave.filter(status="APPROVED", from_date__lte=today, to_date__gte=today).values_list(
            "staff_id", flat=True
        )
        if pk in employees and f"s{pk}" not in present
    }
    away = {pk for pk in employees if f"s{pk}" not in present}
    return {
        "employees": len(employees),
        "present_today": len(present),
        "in_office": len({_person(row) for row in rows if row["check_in"] and not row["check_out"]}),
        "checked_out": len({_person(row) for row in rows if row["check_out"]}),
        "late_today": len({_person(row) for row in rows if row["status"] == Attendance.STATUS_LATE}),
        "on_leave": len(on_leave),
        "not_arrived": len(away - on_leave),
        "pending_leave": leave.filter(status="PENDING").count(),
    }


class DashboardGlanceAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(
            {
                "warehouse": _warehouse_stats(),
                "analytics": _analytics_stats(),
                "hr": _hr_stats(),
                "generated_at": timezone.now().isoformat(),
            }
        )
