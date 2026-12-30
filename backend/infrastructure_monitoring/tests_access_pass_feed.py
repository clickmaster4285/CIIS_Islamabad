from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from infrastructure_monitoring.lane_devices import apply_hikvision_face_events, collect_refused_faces
from infrastructure_monitoring.models import LaneAttendanceUse, LaneDevice, LaneRole
from users.models import Staff

URL = "/api/infra/access-passes/"


def client_for(role, **extra):
    user = get_user_model().objects.create_user(username=f"u_{role.lower()}", password="Right-pass-987", role=role, phone="0", **extra)
    client = APIClient()
    client.force_authenticate(user)
    return client


class AccessPassFeedTests(TestCase):
    def setUp(self):
        self.client = client_for("IT_SUPERADMIN", location="Islamabad")
        self.staff = Staff.objects.create(full_name="Ali Khan")
        self.device = LaneDevice.objects.create(
            role=LaneRole.FACE_ENTRY, name="Front door", attendance_use=LaneAttendanceUse.CHECK_IN
        )
        self.now = timezone.now().replace(microsecond=0)

    def scan(self, serial, *, who=None, ago=timedelta(seconds=30), device=None):
        apply_hikvision_face_events(
            device or self.device,
            [{"time": (self.now - ago).isoformat(), "employeeNoString": str(who or self.staff.pk), "major": 5, "minor": 75, "serialNo": serial}],
        )

    def poll(self, cursor=None, client=None):
        params = {"after_pass": cursor["last_pass"], "after_log": cursor["last_log"]} if cursor else {}
        return (client or self.client).get(URL, params).json()

    def test_first_call_does_not_replay_and_each_pass_comes_once(self):
        self.scan(1)
        first = self.poll()
        self.assertEqual(first["passes"], [])
        self.scan(2, ago=timedelta(seconds=5))
        second = self.poll(first)
        self.assertEqual([(p["name"], p["event"], p["place"]) for p in second["passes"]], [("Ali Khan", "passed", "Front door")])
        self.scan(2, ago=timedelta(seconds=5))  # the reader's log is read again every time
        self.assertEqual(self.poll(second)["passes"], [])

    def test_attendance_is_marked(self):
        start = self.poll()
        self.scan(1)
        self.assertEqual(self.poll(start)["passes"][0]["event"], "check_in")
        out = LaneDevice.objects.create(role=LaneRole.TURNSTILE_FACE, name="Exit", attendance_use=LaneAttendanceUse.CHECK_OUT)
        start = self.poll()
        self.scan(2, ago=timedelta(seconds=5), device=out)
        self.assertEqual(self.poll(start)["passes"][0]["event"], "check_out")

    def test_reader_not_used_for_attendance_still_notifies(self):
        device = LaneDevice.objects.create(role=LaneRole.TURNSTILE_FACE, name="6th floor", attendance_use=LaneAttendanceUse.NONE)
        start = self.poll()
        self.scan(1, device=device)
        self.assertEqual([(p["event"], p["place"]) for p in self.poll(start)["passes"]], [("passed", "6th floor")])

    def test_person_not_in_employees(self):
        start = self.poll()
        self.scan(1, who=99999)
        self.assertEqual([(p["event"], p["name"]) for p in self.poll(start)["passes"]], [("unknown", "99999")])

    def test_old_backlog_is_not_announced(self):
        start = self.poll()
        self.scan(1, ago=timedelta(hours=3))
        self.assertEqual(self.poll(start)["passes"], [])

    def test_reader_with_a_slow_clock_still_notifies(self):
        start = self.poll()
        self.scan(1, ago=timedelta(minutes=34))
        self.scan(2, who=99999, ago=timedelta(minutes=33))
        self.assertEqual([p["event"] for p in self.poll(start)["passes"]], ["check_in", "unknown"])

    def test_backlog_announces_only_the_last_passes_of_the_reader(self):
        start = self.poll()
        self.scan(1, ago=timedelta(minutes=90))
        self.scan(2, ago=timedelta(minutes=34))
        self.assertEqual(len(self.poll(start)["passes"]), 1)

    def test_refused_faces(self):
        def refused(*seconds_ago):
            rows = [
                {"major": 5, "minor": 76, "serialNo": 100 + s, "time": (self.now - timedelta(minutes=34, seconds=s)).isoformat()}
                for s in seconds_ago
            ]
            answer = Mock(status_code=200, json=lambda: {"AcsEvent": {"responseStatusStrg": "OK", "InfoList": rows}})
            with patch("infrastructure_monitoring.lane_devices._request", return_value=answer):
                collect_refused_faces(self.device, "http://x")

        start = self.poll()
        refused(200, 60, 55)  # the last two are the same person trying again
        second = self.poll(start)
        self.assertEqual([(p["event"], p["place"]) for p in second["passes"]], [("refused", "Front door")] * 2)
        refused(200, 60, 55)  # the reader's log is read again every time
        self.assertEqual(self.poll(second)["passes"], [])

    def test_who_may_see_it(self):
        self.assertEqual(APIClient().get(URL).status_code, 401)
        self.assertEqual(client_for("GUARD").get(URL).status_code, 403)
        self.assertEqual(client_for("HR").get(URL).status_code, 200)
        start = self.poll()
        self.scan(1)
        elsewhere = client_for("LOCATION_ADMIN", location="KOHAT")
        self.assertEqual(self.poll(start, elsewhere)["passes"], [])
