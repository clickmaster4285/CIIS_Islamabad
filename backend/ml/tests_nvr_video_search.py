"""Find in Video over NVR recordings: time maths, limits, API and a full job with a fake NVR."""

from __future__ import annotations

import shutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from cameras.models import Camera, Nvr, Site
from ml import job_store
from ml import nvr_video_search as nvs
from users.models import User

R = nvs.Recording


def dt(text: str) -> datetime:
    return datetime.fromisoformat(text)


class RecordingMathTests(TestCase):
    def test_merge_clips_to_window_and_joins_touching(self):
        merged = nvs.merge_recordings(
            [
                R(dt("2026-11-13 09:00:00"), dt("2026-11-13 10:00:00")),
                R(dt("2026-11-13 10:00:01"), dt("2026-11-13 11:00:00")),  # 1 s gap: same recording
                R(dt("2026-11-13 12:00:00"), dt("2026-11-13 13:00:00")),
                R(dt("2026-11-13 14:00:00"), dt("2026-11-13 15:00:00")),  # outside window
            ],
            dt("2026-11-13 09:30:00"),
            dt("2026-11-13 12:30:00"),
        )
        self.assertEqual(
            [(r.start, r.end) for r in merged],
            [
                (dt("2026-11-13 09:30:00"), dt("2026-11-13 11:00:00")),
                (dt("2026-11-13 12:00:00"), dt("2026-11-13 12:30:00")),
            ],
        )

    def test_split_pieces(self):
        pieces = nvs.split_pieces([R(dt("2026-11-13 09:00:00"), dt("2026-11-13 09:40:00"))], 15)
        self.assertEqual([(p.end - p.start).total_seconds() / 60 for p in pieces], [15, 15, 10])

    def test_offset_text(self):
        self.assertEqual(nvs._fmt_offset(timedelta(days=-27, hours=-1, minutes=-5)), "27 days 1 h 5 min behind")
        self.assertEqual(nvs._fmt_offset(timedelta(minutes=3)), "3 min ahead")


class FakeRecorder:
    """NVR clock 27 days behind; one recording 10:00-10:20 NVR time on every channel."""

    offset = timedelta(days=-27)

    def __init__(self, nvr):
        self.nvr = nvr
        self.asked: list[tuple[datetime, datetime]] = []
        self.downloads: list[tuple[datetime, datetime]] = []

    def clock_offset(self):
        return self.offset

    def find_recordings(self, channel, start, end):
        self.asked.append((start, end))
        day = start.date()
        rec = R(datetime.combine(day, datetime.min.time()) + timedelta(hours=10),
                datetime.combine(day, datetime.min.time()) + timedelta(hours=10, minutes=20))
        return nvs.merge_recordings([rec], start, end)

    def download(self, channel, start, end, dest, *, should_stop=lambda: False):
        self.downloads.append((start, end))
        dest.write_bytes(b"video")
        return 5


class NvrSearchApiTests(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        # The job runs inline here; in its real thread it drops stale DB connections, which would
        # close the test's transaction connection.
        patcher = mock.patch.object(nvs, "close_old_connections")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user = User.objects.create_user(username="searcher", password="x" * 12, role="admin")
        site = Site.objects.create(code="ISB", name="Islamabad")
        self.nvr = Nvr.objects.create(site=site, name="NVR-1", ip_address="10.0.0.9", brand="hikvision",
                                      username="admin", password="secret")
        self.cam = Camera.objects.create(nvr=self.nvr, channel=1, name="Gate", location="ISB")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _image(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return SimpleUploadedFile("q.jpg", b"\xff\xd8jpeg", content_type="image/jpeg")

    def test_limits_endpoint(self):
        res = self.client.get("/api/ml/search/nvr/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["max_hours"], nvs.max_hours())

    def test_rejects_bad_windows_and_brands(self):
        now = timezone.localtime().replace(tzinfo=None, microsecond=0)
        cases = [
            ({"start": "", "end": ""}, "required"),
            ({"start": (now - timedelta(hours=1)).isoformat(), "end": (now - timedelta(hours=2)).isoformat()}, "after start"),
            ({"start": (now - timedelta(hours=30)).isoformat(), "end": now.isoformat()}, "at most"),
            ({"start": (now + timedelta(hours=2)).isoformat(), "end": (now + timedelta(hours=3)).isoformat()}, "future"),
        ]
        with mock.patch("ml.views.ml_service_enabled", return_value=True):
            for body, text in cases:
                res = self.client.post("/api/ml/search/nvr/", {"image": self._image(), "camera_ids": str(self.cam.pk), **body})
                self.assertEqual(res.status_code, 400, body)
                self.assertIn(text, res.data["detail"])
            self.nvr.brand = "dahua"
            self.nvr.save()
            res = self.client.post("/api/ml/search/nvr/", {
                "image": self._image(), "camera_ids": str(self.cam.pk),
                "start": (now - timedelta(hours=1)).isoformat(), "end": now.isoformat()})
            self.assertEqual(res.status_code, 400)
            self.assertIn("Hikvision", res.data["detail"])

    def test_camera_hours_limit(self):
        cams = [Camera.objects.create(nvr=self.nvr, channel=c, name=f"C{c}", location="ISB") for c in range(2, 5)]
        now = timezone.localtime().replace(tzinfo=None, microsecond=0)
        with override_settings(FIND_IN_NVR_MAX_CAMERA_HOURS=6):
            with self.assertRaisesMessage(nvs.NvrSearchError, "Too much video"):
                nvs.validate_request(self.user, [c.pk for c in cams], now - timedelta(hours=3), now)

    def test_full_job_with_fake_nvr_maps_times_and_cleans_up(self):
        fake = FakeRecorder(self.nvr)
        # Real (server) window 10:00-11:00 on a past day; the NVR holds it 27 days earlier.
        day = (timezone.localtime() - timedelta(days=1)).date()
        start = datetime.combine(day, datetime.min.time()) + timedelta(hours=10)
        end = start + timedelta(hours=1)
        ml_result = {
            "query": {"label": "person", "has_face": True, "has_reid": True, "preview_jpeg_b64": ""},
            "video": {"frames_scanned": 300},
            "segments": [{"start_sec": 118.0, "end_sec": 122.0, "peak_t_sec": 120.0, "peak_score": 0.71,
                          "match_type": "face", "hit_count": 3, "preview_jpeg_b64": ""}],
        }

        def fake_remux(src, dest):
            dest.write_bytes(b"mp4")
            return True

        with override_settings(MEDIA_ROOT=self.media, FIND_IN_NVR_PIECE_MINUTES=15), \
                mock.patch.object(nvs, "get_recorder", return_value=fake), \
                mock.patch.object(nvs, "_remux", side_effect=fake_remux), \
                mock.patch.object(nvs, "cut_clip", return_value=True), \
                mock.patch("ml.client.ml_start_video_search", return_value={"job_id": "ml1"}), \
                mock.patch("ml.client.ml_poll_video_search", return_value={"status": "done", "result": ml_result}), \
                mock.patch.object(nvs.threading, "Thread") as thread:
            payload = nvs.start_job(self._image(), {
                "camera_ids": [self.cam.pk], "start": start, "end": end, "clip_seconds": 4}, owner_id=self.user.pk)
            target, args = thread.call_args.kwargs["target"], thread.call_args.kwargs["args"]
            target(*args)  # run the job inline
            folder = Path(self.media) / "video_search" / payload["job_id"]
            row = job_store.read_status(folder)

        self.assertEqual(row["status"], "done", row.get("message"))
        # Asked the NVR in its own (wrong) clock.
        self.assertEqual(fake.asked, [(start + fake.offset, end + fake.offset)])
        # 20 min recorded -> two pieces (15 + 5 min), one download each.
        self.assertEqual([(e - s).total_seconds() / 60 for s, e in fake.downloads], [15, 5])
        result = row["result"]
        self.assertEqual(result["cameras"][0]["recorded_seconds"], 1200)
        self.assertEqual(result["cameras"][0]["scanned_seconds"], 1200)
        self.assertIn("27 days behind", result["warnings"][0])
        # Each piece reported a match 120 s in; times come back as real (server) times.
        peaks = [datetime.fromisoformat(m["peak_at"]).replace(tzinfo=None) for m in result["segments"]]
        self.assertEqual(peaks, [start + timedelta(seconds=120), start + timedelta(minutes=15, seconds=120)])
        self.assertEqual(result["segments"][0]["camera_name"], "Gate")
        self.assertTrue(result["segments"][0]["clip_url"].endswith("clip_001.mp4"))
        # Nothing large left behind.
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["status.json"])

    def test_cancel_stops_before_next_piece(self):
        fake = FakeRecorder(self.nvr)
        day = (timezone.localtime() - timedelta(days=1)).date()
        start = datetime.combine(day, datetime.min.time()) + timedelta(hours=10)
        with override_settings(MEDIA_ROOT=self.media), \
                mock.patch.object(nvs, "get_recorder", return_value=fake), \
                mock.patch.object(nvs.threading, "Thread") as thread:
            payload = nvs.start_job(self._image(), {
                "camera_ids": [self.cam.pk], "start": start, "end": start + timedelta(hours=1)}, owner_id=self.user.pk)
            self.assertTrue(nvs.request_cancel(payload["job_id"]))
            thread.call_args.kwargs["target"](*thread.call_args.kwargs["args"])
            row = job_store.read_status(Path(self.media) / "video_search" / payload["job_id"])
        self.assertEqual(row["status"], "done")
        self.assertTrue(row.get("cancelled"))
        self.assertEqual(fake.downloads, [])

    def test_locked_piece_does_not_turn_cancel_into_error(self):
        """Windows: the ML service still holds the piece open when the user stops the search."""
        fake = FakeRecorder(self.nvr)
        day = (timezone.localtime() - timedelta(days=1)).date()
        start = datetime.combine(day, datetime.min.time()) + timedelta(hours=10)
        real_unlink = Path.unlink

        def locked_unlink(path, *a, **kw):
            if path.suffix == ".mp4" and path.name.startswith("piece_"):
                raise PermissionError(32, "being used by another process")
            return real_unlink(path, *a, **kw)

        def fake_remux(src, dest):
            dest.write_bytes(b"mp4")
            return True

        def cancel_during_poll(job_id):
            (Path(self.media) / "video_search" / payload["job_id"] / "cancel").touch()
            return {"status": "running", "progress": 10}

        with override_settings(MEDIA_ROOT=self.media), \
                mock.patch.object(nvs, "get_recorder", return_value=fake), \
                mock.patch.object(nvs, "_remux", side_effect=fake_remux), \
                mock.patch.object(Path, "unlink", locked_unlink), \
                mock.patch.object(nvs.threading, "Thread") as thread, \
                mock.patch("ml.client.ml_start_video_search", return_value={"job_id": "ml1"}), \
                mock.patch("ml.client.ml_poll_video_search", side_effect=cancel_during_poll), \
                mock.patch.object(nvs.time, "sleep"):
            payload = nvs.start_job(self._image(), {
                "camera_ids": [self.cam.pk], "start": start, "end": start + timedelta(hours=1)}, owner_id=self.user.pk)
            run_call = thread.call_args_list[0]
            run_call.kwargs["target"](*run_call.kwargs["args"])
            row = job_store.read_status(Path(self.media) / "video_search" / payload["job_id"])
            retry_threads = [c for c in thread.call_args_list[1:] if c.kwargs.get("name", "").startswith("nvr-search-cleanup")]
        self.assertEqual(row["status"], "done", row.get("message"))
        self.assertTrue(row.get("cancelled"))
        self.assertTrue(retry_threads, "a locked piece must be retried in the background")

    def test_other_users_cannot_read_or_cancel(self):
        other = User.objects.create_user(username="other", password="y" * 12, role="operator")
        with override_settings(MEDIA_ROOT=self.media), mock.patch.object(nvs.threading, "Thread"):
            payload = nvs.start_job(self._image(), {"camera_ids": [], "start": None, "end": None}, owner_id=self.user.pk)
            client = APIClient()
            client.force_authenticate(other)
            self.assertEqual(client.get(f"/api/ml/search/nvr/?job_id={payload['job_id']}").status_code, 404)
            self.assertEqual(client.delete(f"/api/ml/search/nvr/?job_id={payload['job_id']}").status_code, 404)


class JobStoreWindowsLockTests(TestCase):
    """status.json is replaced while the API may be reading it (Windows: WinError 5/32)."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def test_write_retries_when_target_is_busy(self):
        real_replace = Path.replace
        calls = {"n": 0}

        def flaky_replace(src, dest):
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError(5, "Access is denied")
            return real_replace(src, dest)

        with mock.patch.object(Path, "replace", flaky_replace), mock.patch.object(job_store.time, "sleep"):
            job_store.write_status(self.dir, {"status": "running", "progress": 10})
        self.assertEqual(job_store._read_raw(self.dir)["progress"], 10)
        self.assertEqual(calls["n"], 3)

    def test_read_retries_when_file_is_busy(self):
        job_store.write_status(self.dir, {"status": "running", "progress": 20})
        real_read = Path.read_text
        calls = {"n": 0}

        def flaky_read(path, *a, **kw):
            calls["n"] += 1
            if calls["n"] < 2:
                raise PermissionError(32, "being used by another process")
            return real_read(path, *a, **kw)

        with mock.patch.object(Path, "read_text", flaky_read), mock.patch.object(job_store.time, "sleep"):
            self.assertEqual(job_store._read_raw(self.dir)["progress"], 20)
