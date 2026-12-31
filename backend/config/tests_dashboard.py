from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from users.models import Attendance, LeaveRequest, LeaveType, Staff


class DashboardGlanceTests(TestCase):
    def test_staff_numbers(self):
        user = get_user_model().objects.create_user(username="u_dash", password="Right-pass-987", role="HR", phone="0")
        early, late, away, leave = (Staff.objects.create(full_name=n) for n in ("Early", "Late", "Away", "Leave"))
        today = timezone.localdate()
        nine = timezone.localtime().replace(hour=9, minute=0, second=0, microsecond=0)
        Attendance.objects.create(
            staff=early, date=today, status="present", check_in=nine, check_out=nine + timedelta(hours=8)
        )
        Attendance.objects.create(staff=late, date=today, status="late", check_in=nine + timedelta(hours=1))
        kind = LeaveType.objects.create(name="Annual", code="T-ANNUAL")
        for staff, status in ((leave, "APPROVED"), (early, "APPROVED"), (away, "PENDING")):
            LeaveRequest.objects.create(staff=staff, leave_type=kind, from_date=today, to_date=today, days=1, status=status)
        client = APIClient()
        client.force_authenticate(user)
        data = client.get("/api/dashboard/glance/").json()
        self.assertEqual(
            data["hr"],
            {
                "employees": 4,
                "present_today": 2,
                "in_office": 1,
                "checked_out": 1,
                "late_today": 1,
                "on_leave": 1,  # "Early" has leave but came in
                "not_arrived": 1,
                "pending_leave": 1,
            },
        )
        self.assertEqual((data["analytics"]["on_time_pct"], data["analytics"]["peak_hours"]), (50, "7AM - 11AM"))
