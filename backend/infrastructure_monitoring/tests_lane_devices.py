from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from infrastructure_monitoring.lane_devices import apply_hikvision_face_events, parse_alarm_body, parse_dahua_kv, push_photo
from infrastructure_monitoring.models import LaneAlarm, LaneAttendanceUse, LaneDevice, LaneRole
from users.models import Attendance, Staff

User = get_user_model()


class AlarmParseTests(TestCase):
    def test_input_state_explains_the_alarm(self):
        parsed = parse_alarm_body("result=1\nchannels[0].state=1\nchannels[1].state=0\n")
        self.assertTrue(parsed["alarming"])
        self.assertIn("Alarm input 1", parsed["reason"])

    def test_quiet_body_is_not_an_alarm(self):
        parsed = parse_alarm_body("result=0\nchannels[0].state=0\n")
        self.assertFalse(parsed["alarming"])

    def test_zone_line_is_kept_as_the_reason(self):
        parsed = parse_alarm_body("zone[2].left=1\n")
        self.assertTrue(parsed["alarming"])
        self.assertIn("zone[2].left=1", parsed["reason"])

    def test_kv_parser(self):
        self.assertEqual(parse_dahua_kv("type=ASI\nsn=ABC\n").get("type"), "ASI")


class LaneDeviceApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="lane-it",
            password="pass12345",
            email="lane@ciis.test",
            phone="03000000009",
            role="IT_SUPERADMIN",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _add(self, role, **extra):
        body = {"role": role, "name": extra.pop("name", ""), "port": 80, "username": "admin", "password": "secret"}
        body.update(extra)
        response = self.client.post("/api/infra/lane-devices/", body, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def test_list_starts_empty_and_the_same_kind_can_be_added_twice(self):
        listing = self.client.get("/api/infra/lane-devices/")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.data["devices"], [])
        first = self._add("face_entry", name="Gate A face", ip_address="10.0.0.8")
        second = self._add("face_entry", name="Gate B face", ip_address="10.0.0.18")
        self.assertNotEqual(first["id"], second["id"])
        again = self.client.get("/api/infra/lane-devices/")
        self.assertEqual([row["name"] for row in again.data["devices"]], ["Gate A face", "Gate B face"])

    def test_save_keeps_a_blank_password(self):
        created = self._add("face_entry", name="Front face", ip_address="10.0.0.8")
        self.client.put(
            f"/api/infra/lane-devices/{created['id']}/",
            {"name": "Front face", "ip_address": "10.0.0.8", "port": 80, "username": "admin", "password": ""},
            format="json",
        )
        device = LaneDevice.objects.get(pk=created["id"])
        self.assertEqual(device.password, "secret")

    def test_detail_shows_the_employee_and_the_access_picture(self):
        created = self._add("face_entry", name="Front door", ip_address="10.0.0.8", attendance_use="check_in")
        staff = Staff.objects.create(full_name="Sohaib Mushtaq")
        device = LaneDevice.objects.get(pk=created["id"])
        when = timezone.localtime().replace(hour=10, minute=5, second=0, microsecond=0)
        apply_hikvision_face_events(
            device,
            [
                {
                    "time": when.isoformat(),
                    "employeeNoString": str(staff.pk),
                    "name": "Sohaib Mushtaq",
                    "major": 5,
                    "minor": 75,
                    "serialNo": 21,
                    "_photo": _tiny_jpeg(),
                }
            ],
        )
        detail = self.client.get(f"/api/infra/lane-devices/{created['id']}/")
        self.assertEqual(detail.status_code, 200)
        passes = detail.data["passes"]
        self.assertEqual(len(passes), 1)
        self.assertEqual(passes[0]["staff_name"], "Sohaib Mushtaq")
        self.assertTrue(passes[0]["image"])
        self.assertEqual(passes[0]["label"], "Check-in")
        self.assertIsNotNone(passes[0]["check_in"])
        self.assertIsNone(passes[0]["check_out"])

    def test_detail_lists_the_add_log(self):
        created = self._add("face_entry", name="Front door", ip_address="10.0.0.8")
        detail = self.client.get(f"/api/infra/lane-devices/{created['id']}/")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["device"]["name"], "Front door")
        self.assertTrue(any("Added" in row["message"] for row in detail.data["logs"]))

    def test_remove_device(self):
        created = self._add("turnstile_face", name="Turnstile 2", ip_address="10.0.0.11")
        response = self.client.delete(f"/api/infra/lane-devices/{created['id']}/")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(LaneDevice.objects.filter(pk=created["id"]).exists())

    @patch("infrastructure_monitoring.lane_devices.requests.request")
    def test_connection_check_stores_the_device_answer(self, request):
        created = self._add("walkthrough", name="Arch 1", ip_address="10.0.0.9")
        response_ok = type("R", (), {})()
        response_ok.status_code = 200
        response_ok.text = "type=WalkThrough\n"
        request.return_value = response_ok

        result = self.client.post(f"/api/infra/lane-devices/{created['id']}/test/")
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.data["ok"])
        self.assertIn("WalkThrough", result.data["message"])

    @patch("infrastructure_monitoring.lane_devices.requests.request")
    def test_alarm_check_saves_the_reason(self, request):
        created = self._add("walkthrough", name="Arch 1", ip_address="10.0.0.9")

        def fake_request(method, url, **kwargs):
            response = type("R", (), {})()
            response.status_code = 200
            if "getInState" in url:
                response.text = "channels[2].state=1\n"
            else:
                response.text = "type=Gate\n"
            return response

        request.side_effect = fake_request
        result = self.client.post(f"/api/infra/lane-devices/{created['id']}/alarm/")
        self.assertTrue(result.data["alarming"])
        self.assertEqual(LaneAlarm.objects.count(), 1)
        self.assertIn("Alarm input 3", LaneAlarm.objects.get().reason)

    @patch("infrastructure_monitoring.lane_devices.requests.request")
    def test_http_port_follows_https_redirect_and_reads_hikvision(self, request):
        created = self._add("face_entry", name="Hikvision door", ip_address="10.0.0.20")

        def fake_request(method, url, **kwargs):
            if url.startswith("https://10.0.0.20:80"):
                raise AssertionError("HTTPS must not be used on port 80")
            response = type("R", (), {})()
            response.headers = {}
            response.text = ""
            response.status_code = 404
            if url == "http://10.0.0.20:80/":
                response.status_code = 301
                response.headers = {"Location": "https://10.0.0.20:443/doc/index.html"}
                return response
            if url.startswith("https://10.0.0.20:443/") and url.endswith("/"):
                response.status_code = 200
                response.text = "<html></html>"
                return response
            if "ISAPI/System/deviceInfo" in url and url.startswith("https://10.0.0.20:443"):
                response.status_code = 200
                response.text = "<DeviceInfo><deviceName>Front door</deviceName><model>DS-K1T</model></DeviceInfo>"
                return response
            return response

        request.side_effect = fake_request
        result = self.client.post(f"/api/infra/lane-devices/{created['id']}/test/")
        self.assertTrue(result.data["ok"], result.data)
        self.assertIn("Hikvision", result.data["message"])
        self.assertIn("DS-K1T", result.data["message"])

    @patch("infrastructure_monitoring.lane_devices.device_base_urls", return_value=["https://10.0.0.20:443"])
    @patch("infrastructure_monitoring.lane_devices.requests.request")
    def test_hikvision_face_uses_isapi_and_not_the_dahua_page(self, request, _bases):
        device = LaneDevice.objects.create(
            role=LaneRole.FACE_ENTRY,
            name="Front door",
            ip_address="10.0.0.20",
            port=80,
            username="admin",
            password="secret",
            device_summary="Hikvision · DS-K1T323MBFWX-E1",
            last_test_ok=True,
        )
        seen = []

        def fake_request(method, url, **kwargs):
            seen.append((method, url))
            response = type("R", (), {})()
            response.status_code = 200
            response.text = '{"statusCode": 1, "statusString": "OK"}'
            return response

        request.side_effect = fake_request
        result = push_photo(device, user_id="2", user_name="Ali", photo=_tiny_jpeg(), filename="face.jpg")
        self.assertTrue(result["ok"], result)
        self.assertTrue(any("UserInfo/Record" in url for _method, url in seen))
        self.assertTrue(any("FaceDataRecord" in url for _method, url in seen))
        self.assertFalse(any("FaceInfoManager" in url for _method, url in seen))

    @patch("infrastructure_monitoring.lane_devices.device_base_urls", return_value=["http://10.0.0.9:80"])
    @patch("infrastructure_monitoring.lane_devices.requests.request")
    def test_dahua_face_still_uses_face_info_manager(self, request, _bases):
        device = LaneDevice.objects.create(
            role=LaneRole.FACE_ENTRY,
            name="Dahua door",
            ip_address="10.0.0.9",
            port=80,
            username="admin",
            password="secret",
            device_summary="Dahua · ASI",
            last_test_ok=True,
        )
        seen = []

        def fake_request(method, url, **kwargs):
            seen.append(url)
            response = type("R", (), {})()
            response.status_code = 200
            response.text = "OK"
            return response

        request.side_effect = fake_request
        result = push_photo(device, user_id="2", user_name="Ali", photo=b"jpeg", filename="face.jpg")
        self.assertTrue(result["ok"], result)
        self.assertTrue(any("FaceInfoManager.cgi" in url for url in seen))


class AccessCheckInTests(TestCase):
    def test_entry_machine_saves_the_first_pass_and_does_not_write_exit(self):
        staff = Staff.objects.create(full_name="Ali Khan")
        device = LaneDevice.objects.create(
            role=LaneRole.FACE_ENTRY,
            name="Front door",
            ip_address="10.0.0.20",
            port=80,
            username="admin",
            password="secret",
            attendance_use=LaneAttendanceUse.CHECK_IN,
            device_summary="Hikvision",
            last_test_ok=True,
        )
        first = timezone.localtime().replace(hour=10, minute=5, second=0, microsecond=0)
        later = first.replace(hour=15)
        apply_hikvision_face_events(
            device,
            [
                {"time": later.isoformat(), "employeeNoString": str(staff.pk), "name": "Ali Khan", "major": 5, "minor": 75},
                {"time": first.isoformat(), "employeeNoString": str(staff.pk), "name": "Ali Khan", "major": 5, "minor": 75},
            ],
        )
        record = Attendance.objects.get(staff=staff)
        self.assertEqual(record.check_in, first)
        self.assertIsNone(record.check_out)
        self.assertEqual(record.source, Attendance.SOURCE_ACCESS)

    def test_check_in_keeps_the_picture_from_the_access_control(self):
        staff = Staff.objects.create(full_name="Ali Khan")
        device = LaneDevice.objects.create(
            role=LaneRole.FACE_ENTRY,
            name="Front door",
            ip_address="10.0.0.20",
            port=80,
            username="admin",
            password="secret",
            attendance_use=LaneAttendanceUse.CHECK_IN,
        )
        when = timezone.localtime().replace(hour=10, minute=5, second=0, microsecond=0)
        apply_hikvision_face_events(
            device,
            [
                {
                    "time": when.isoformat(),
                    "employeeNoString": str(staff.pk),
                    "name": "Ali Khan",
                    "major": 5,
                    "minor": 75,
                    "_photo": _tiny_jpeg(),
                }
            ],
        )
        record = Attendance.objects.get(staff=staff)
        self.assertTrue(record.image)
        self.assertTrue(record.image.name.endswith(".jpg"))
        from users.models import AttendanceSighting

        self.assertEqual(AttendanceSighting.objects.filter(staff=staff).count(), 1)
        self.assertTrue(AttendanceSighting.objects.get(staff=staff).image)

    def test_exit_machine_saves_check_out_only_after_check_in(self):
        staff = Staff.objects.create(full_name="Ali Khan")
        entry = timezone.localtime().replace(hour=9, minute=0, second=0, microsecond=0)
        Attendance.objects.create(staff=staff, date=timezone.localdate(entry), check_in=entry, source=Attendance.SOURCE_MANUAL)
        device = LaneDevice.objects.create(
            role=LaneRole.FACE_ENTRY,
            name="Exit door",
            ip_address="10.0.0.21",
            port=80,
            username="admin",
            password="secret",
            attendance_use=LaneAttendanceUse.CHECK_OUT,
        )
        leaving = entry.replace(hour=17)
        apply_hikvision_face_events(
            device,
            [{"time": leaving.isoformat(), "employeeNoString": str(staff.pk), "major": 5, "minor": 75}],
        )
        record = Attendance.objects.get(staff=staff)
        self.assertEqual(record.check_in, entry)
        self.assertEqual(record.check_out, leaving)

    def test_premises_entry_does_not_mark_attendance(self):
        staff = Staff.objects.create(full_name="Ali Khan")
        device = LaneDevice.objects.create(
            role=LaneRole.FACE_ENTRY,
            name="Office door",
            ip_address="10.0.0.22",
            port=80,
            username="admin",
            password="secret",
            attendance_use=LaneAttendanceUse.PREMISES_ENTRY,
        )
        when = timezone.localtime().replace(hour=11, minute=0, second=0, microsecond=0)
        apply_hikvision_face_events(
            device,
            [{"time": when.isoformat(), "employeeNoString": str(staff.pk), "major": 5, "minor": 75, "serialNo": 9}],
        )
        self.assertFalse(Attendance.objects.filter(staff=staff).exists())
        from users.attendance_day import _access_premises
        from users.models import AttendanceSighting

        sighting = AttendanceSighting.objects.get(staff=staff)
        self.assertEqual(sighting.kind, AttendanceSighting.KIND_ENTRANCE)
        code, label = _access_premises(sighting.kind, LaneAttendanceUse.PREMISES_ENTRY)
        self.assertEqual(code, "inside")
        self.assertEqual(label, "Inside office premises")

    def test_unused_access_control_keeps_the_picture_and_skips_attendance(self):
        staff = Staff.objects.create(full_name="Ali Khan")
        device = LaneDevice.objects.create(
            role=LaneRole.FACE_ENTRY,
            name="Spare reader",
            ip_address="10.0.0.23",
            port=80,
            username="admin",
            password="secret",
            attendance_use=LaneAttendanceUse.NONE,
        )
        when = timezone.localtime().replace(hour=11, minute=10, second=0, microsecond=0)
        apply_hikvision_face_events(
            device,
            [
                {
                    "time": when.isoformat(),
                    "employeeNoString": str(staff.pk),
                    "major": 5,
                    "minor": 75,
                    "serialNo": 11,
                    "_photo": _tiny_jpeg(),
                }
            ],
        )
        from users.models import AttendanceSighting

        self.assertFalse(Attendance.objects.filter(staff=staff).exists())
        sighting = AttendanceSighting.objects.get(staff=staff)
        self.assertTrue(sighting.image)
        self.assertEqual(sighting.place, "Spare reader")


class PicturePollTests(TestCase):
    def test_a_stored_picture_is_not_downloaded_again(self):
        from infrastructure_monitoring.lane_devices import download_new_pictures

        staff = Staff.objects.create(full_name="Ali Khan")
        device = LaneDevice.objects.create(
            role=LaneRole.FACE_ENTRY,
            name="Front door",
            ip_address="10.0.0.30",
            username="admin",
            password="secret",
            attendance_use=LaneAttendanceUse.CHECK_IN,
        )
        when = timezone.localtime().replace(hour=9, minute=30, second=0, microsecond=0)

        def scan(serial):
            return {
                "time": when.isoformat(),
                "employeeNoString": str(staff.pk),
                "major": 5,
                "minor": 75,
                "serialNo": serial,
                "pictureURL": f"/LOCALS/pic/{serial}.jpg",
            }

        stranger = {**scan(2), "employeeNoString": "99999"}
        with patch(
            "infrastructure_monitoring.lane_devices._download_event_picture", return_value=_tiny_jpeg()
        ) as download:
            first = [scan(1), stranger]
            self.assertEqual(download_new_pictures(device, [(row, "http://x") for row in first]), 1)
            apply_hikvision_face_events(device, first)
            again = [scan(1), stranger]
            self.assertEqual(download_new_pictures(device, [(row, "http://x") for row in again]), 0)
        self.assertEqual(download.call_count, 1)
        self.assertNotIn("_photo", again[0])


class SendBestPhotoTests(TestCase):
    """The first photo of an employee may look at the floor: the machine then finds no face in it."""

    def setUp(self):
        from infrastructure_monitoring import lane_devices

        lane_devices._PHOTO_TILT.clear()
        self.addCleanup(lane_devices._PHOTO_TILT.clear)
        Staff.objects.create(full_name="Ali Khan")
        self.device = LaneDevice.objects.create(
            role=LaneRole.FACE_ENTRY, name="Front door", ip_address="10.0.0.30", username="a", password="b", last_test_ok=True
        )

    def send(self, analyze, refuse=()):
        from infrastructure_monitoring.lane_devices import _NO_FACE_IN_PHOTO, send_enrolled_faces

        sent = []

        def push(device, *, photo, **_):
            sent.append(photo)
            return {"ok": False, "message": _NO_FACE_IN_PHOTO} if photo in refuse else {"ok": True, "message": "ok"}

        base = "infrastructure_monitoring.lane_devices"
        with (
            patch("users.staff_photos.staff_display_photo_paths", return_value=["down.jpg", "ok.jpg", "side.jpg"]),
            patch("django.core.files.storage.default_storage.open", side_effect=lambda p, m: BytesIO(p.encode())),
            patch("ml.client.ml_analyze_faces", side_effect=analyze),
            patch(f"{base}.push_photo", side_effect=push),
        ):
            return send_enrolled_faces(self.device), sent

    @staticmethod
    def pose(blob):
        yaw, pitch = {b"down.jpg": (0, -59), b"ok.jpg": (0, 12), b"side.jpg": (-46, -14)}[blob]
        return {"faces": [{"bbox": [0, 0, 9, 9], "pose": {"yaw": yaw, "pitch": pitch}}]}

    def test_most_front_facing_photo_is_sent(self):
        result, sent = self.send(self.pose)
        self.assertEqual((result["sent"], result["failed"], sent), (1, 0, [b"ok.jpg"]))

    def test_next_photo_is_tried_and_the_name_is_told(self):
        result, sent = self.send(self.pose, refuse=[b"ok.jpg"])
        self.assertEqual((result["sent"], sent), (1, [b"ok.jpg", b"side.jpg"]))
        result, _sent = self.send(self.pose, refuse=[b"ok.jpg", b"side.jpg", b"down.jpg"])
        self.assertIn("1 failed. Ali Khan:", result["message"])

    def test_without_the_ml_node_the_photos_are_still_sent(self):
        from ml.client import MLServiceError

        result, sent = self.send(MLServiceError("down", 503))
        self.assertEqual((result["sent"], sent), (1, [b"down.jpg"]))


def _tiny_jpeg() -> bytes:
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (40, 40), (20, 40, 60)).save(buf, format="JPEG")
    return buf.getvalue()
