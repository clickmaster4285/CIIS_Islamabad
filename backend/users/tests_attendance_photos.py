"""Separate check-in / check-out proof photos and the CCTV minimum-hours rule."""

import importlib
import shutil
import tempfile
from datetime import datetime, timedelta

import numpy as np
from django.apps import apps as django_apps
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.utils import timezone

from recognition.models import DetectionSnapshot
from recognition.services.snapshot_saver import save_detection_snapshot
from users.attendance_service import AttendanceDecisionEngine
from users.models import Attendance, Staff

MEDIA = tempfile.mkdtemp()


@override_settings(MEDIA_ROOT=MEDIA, ATTENDANCE_MIN_CHECKOUT_AFTER_IN_MINUTES=1, ATTENDANCE_MIN_CHECKOUT_HOURS=4)
class AttendancePhotoTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        self.staff = Staff.objects.create(
            full_name="Photo Staff", cnic="12345-1234567-9", address="x", department="HR",
            designation="Officer", emergency_contact="0300-0000000",
        )
        self.t0 = timezone.make_aware(datetime(2026, 7, 21, 9, 0))

    def _punch(self, when, source=Attendance.SOURCE_CCTV):
        decision = AttendanceDecisionEngine.process_recognition(
            staff=self.staff, confidence=0.9, source=source, now=when
        )
        frame = np.full((120, 160, 3), (when.minute * 4) % 255, dtype=np.uint8)
        save_detection_snapshot(
            staff=self.staff, camera_id=0, camera_name="Cam", frame=frame, confidence=0.9,
            attendance_action=decision["action"],
            attendance_record=decision["record"] if decision["action"] in ("check_in", "check_out") else None,
        )
        return decision

    def test_check_out_keeps_check_in_photo_and_follows_latest_check_out(self):
        self.assertEqual(self._punch(self.t0)["action"], "check_in")
        rec = Attendance.objects.get(staff=self.staff)
        check_in_photo = rec.image.name
        self.assertIn("_check_in_", check_in_photo)
        self.assertFalse(rec.check_out_image)

        self.assertEqual(self._punch(self.t0 + timedelta(minutes=30))["action"], "skipped_cooldown")
        rec.refresh_from_db()
        self.assertIsNone(rec.check_out)
        self.assertFalse(rec.check_out_image)

        self.assertEqual(self._punch(self.t0 + timedelta(hours=5))["action"], "check_out")
        rec.refresh_from_db()
        first_out = rec.check_out_image.name
        self.assertEqual(rec.image.name, check_in_photo)
        self.assertIn("_check_out_", first_out)

        self.assertEqual(self._punch(self.t0 + timedelta(hours=8))["action"], "check_out")
        rec.refresh_from_db()
        self.assertEqual(rec.image.name, check_in_photo)
        self.assertNotEqual(rec.check_out_image.name, first_out)
        self.assertFalse(rec.check_out_image.storage.exists(first_out), "old check-out photo is deleted")
        self.assertTrue(rec.image.storage.exists(check_in_photo))

    def test_webcam_punch_is_not_held_by_min_hours(self):
        self._punch(self.t0, source=Attendance.SOURCE_WEBCAM)
        self.assertEqual(self._punch(self.t0 + timedelta(minutes=10), source=Attendance.SOURCE_WEBCAM)["action"], "check_out")

    @override_settings(ATTENDANCE_MIN_CHECKOUT_HOURS=0)
    def test_zero_hours_turns_rule_off(self):
        self._punch(self.t0)
        self.assertEqual(self._punch(self.t0 + timedelta(minutes=10))["action"], "check_out")

    def test_migration_moves_old_check_out_photo_and_restores_check_in(self):
        rec = Attendance.objects.create(staff=self.staff, date=self.t0.date(), check_in=self.t0, check_out=self.t0 + timedelta(hours=6))
        rec.image.save("staff1_check_out_20260721_150000.jpg", ContentFile(b"out"), save=True)
        snap = DetectionSnapshot(staff=self.staff, camera_name="Cam", confidence=0.9, attendance_action="check_in")
        snap.image.save("staff1_cam1_090000.jpg", ContentFile(b"in"), save=True)
        DetectionSnapshot.objects.filter(pk=snap.pk).update(detected_at=self.t0)

        mig = importlib.import_module("users.migrations.0036_attendance_check_out_image")
        mig.split_photos(django_apps, None)

        rec.refresh_from_db()
        self.assertIn("_check_out_", rec.check_out_image.name)
        self.assertIn("_check_in_", rec.image.name)
        with rec.image.open("rb") as fh:
            self.assertEqual(fh.read(), b"in")
