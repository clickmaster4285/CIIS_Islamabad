from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from cameras.models import Camera, Nvr, Site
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

    def test_reader_with_its_own_wording(self):
        door = self.device
        door.pass_message = "{name} authenticated at main door"
        door.save()
        cau = LaneDevice.objects.create(
            role=LaneRole.FACE_ENTRY,
            name="Entry",
            attendance_use=LaneAttendanceUse.CHECK_IN,
            pass_message="{name} entered CAU facility\nAssigned system: {system}",
        )
        start = self.poll()
        self.scan(1)
        self.scan(1, ago=timedelta(seconds=20), device=cau)
        got = self.poll(start)["passes"]
        self.assertEqual([p["message"] for p in got], ["Ali Khan authenticated at main door", "Ali Khan entered CAU facility"])
        self.assertEqual([p["event"] for p in got], ["check_in", "passed"])  # attendance is marked at the first door
        self.staff.assigned_system = "Conference Room 6C-01"
        self.staff.save()
        start = self.poll()
        self.scan(2, ago=timedelta(seconds=10), device=cau)
        self.assertEqual(
            self.poll(start)["passes"][0]["message"],
            "Ali Khan entered CAU facility\nAssigned system: Conference Room 6C-01",
        )
        for text in ("{name} came in", ""):  # saved from the device page; empty = the usual wording again
            body = {"name": "Entry", "port": 80, "attendance_use": "check_in", "pass_message": text}
            saved = self.client.put(f"/api/infra/lane-devices/{cau.pk}/", body, format="json")
            self.assertEqual((saved.status_code, saved.json()["pass_message"]), (200, text))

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

    def test_waiting_request_is_answered_when_something_happens(self):
        import threading
        import time

        from infrastructure_monitoring import access_pass_feed as feed

        newest = [(5, 5, 5)]
        with patch.object(feed, "_newest", lambda: newest[0]):
            bell = feed._Bell()
            threading.Timer(0.5, lambda: newest.__setitem__(0, (5, 5, 6))).start()
            began = time.monotonic()
            self.assertTrue(bell.wait_beyond((5, 5, 5), 10))
            self.assertLess(time.monotonic() - began, 2)
            self.assertTrue(bell.wait_beyond((5, 5, 6), 0.3))  # nothing new: the time runs out
            with patch.object(feed, "_MAX_WAITING", 0):
                self.assertFalse(bell.wait_beyond((5, 5, 6), 10))
            time.sleep(0.5)  # the look-out thread ends when nobody waits

    def test_phone_on_camera(self):
        from cameras.models import DetectionEvent

        site = Site.objects.create(name="ISLAMABAD", code="ISLAMABAD")
        nvr = Nvr.objects.create(site=site, name="N1", ip_address="10.0.0.5")
        camera = Camera.objects.create(nvr=nvr, name="Reception", code="C1", channel=1)
        start = self.poll()
        DetectionEvent.objects.create(camera=camera, class_name="phone_detected", label="x", confidence=0.9, is_alert=True)
        DetectionEvent.objects.create(camera=camera, class_name="crowd", label="x", confidence=0.9, is_alert=True)
        self.assertEqual(self.poll(start)["passes"], [])  # a page from before phone alerts
        params = {"after_pass": start["last_pass"], "after_log": start["last_log"], "after_alert": start["last_alert"]}
        got = self.client.get(URL, params).json()
        self.assertEqual([(p["event"], p["name"]) for p in got["passes"]], [("phone", "Reception")])
        self.assertEqual(client_for("LOCATION_ADMIN", location="KOHAT").get(URL, params).json()["passes"], [])

    def test_live_watch_saves_each_scan_once(self):
        from infrastructure_monitoring.lane_live import ReaderWatch

        def row(serial, minor, seconds, who=None):
            at = (self.now - timedelta(minutes=34) + timedelta(seconds=seconds)).isoformat()
            return {"major": 5, "minor": minor, "serialNo": serial, "time": at, "employeeNoString": who or ""}

        rows = [row(1, 75, 0, str(self.staff.pk)), row(2, 76, 1), row(3, 21, 1)]
        answer = Mock(status_code=200, json=lambda: {"AcsEvent": {"responseStatusStrg": "OK", "InfoList": list(rows)}})
        start = self.poll()
        with patch("infrastructure_monitoring.lane_live.device_base_urls", return_value=["http://x"]):
            watch = ReaderWatch(self.device)
        with patch.object(watch.session, "post", return_value=answer) as post:
            self.assertEqual((watch.step(), watch.step()), (3, 0))
            rows.append(row(4, 75, 1, str(self.staff.pk)))  # same second as the last one seen
            self.assertEqual(watch.step(), 1)
            self.assertEqual(post.call_args.kwargs["json"]["AcsEventCond"]["startTime"], rows[1]["time"])
        self.assertEqual(sorted(p["event"] for p in self.poll(start)["passes"]), ["check_in", "passed", "refused"])

    def test_who_may_see_it(self):
        self.assertEqual(APIClient().get(URL).status_code, 401)
        self.assertEqual(client_for("GUARD").get(URL).status_code, 403)
        self.assertEqual(client_for("HR").get(URL).status_code, 200)
        start = self.poll()
        self.scan(1)
        elsewhere = client_for("LOCATION_ADMIN", location="KOHAT")
        self.assertEqual(self.poll(start, elsewhere)["passes"], [])
