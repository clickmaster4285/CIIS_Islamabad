"""Last sighting on an attendance day: camera, picture, and premises."""

from datetime import datetime

from django.test import TestCase
from django.utils import timezone

from cameras.models import Camera, Nvr, Site
from person_journey.models import JourneyEvent, JourneyPerson
from users.attendance_day import build_attendance_day, camera_premises, last_sighting_for_record, last_sightings_for
from users.models import Attendance, AttendanceSighting, Staff


class AttendanceLastSeenTests(TestCase):
    def setUp(self):
        self.staff = Staff.objects.create(
            full_name="Seen Staff",
            cnic="12345-1234567-1",
            address="x",
            department="HR",
            designation="Officer",
            emergency_contact="0300-0000000",
        )
        self.day = timezone.localdate()
        self.record = Attendance.objects.create(
            staff=self.staff,
            date=self.day,
            check_in=timezone.make_aware(datetime.combine(self.day, datetime.min.time().replace(hour=9))),
            source=Attendance.SOURCE_ACCESS,
        )
        site = Site.objects.create(code="ISB", name="Islamabad")
        nvr = Nvr.objects.create(
            site=site,
            name="NVR-1",
            ip_address="10.0.0.9",
            brand="hikvision",
            username="admin",
            password="secret",
        )
        self.office = Camera.objects.create(
            nvr=nvr, channel=2, name="Office corridor", location="ISB", zone=""
        )
        self.yard = Camera.objects.create(
            nvr=nvr, channel=4, name="Outdoor parking", location="ISB", zone=""
        )
        self.plain = Camera.objects.create(nvr=nvr, channel=1, name="IPdome", location="ISB", zone="")

    def _at(self, hour, minute):
        return timezone.make_aware(datetime.combine(self.day, datetime.min.time().replace(hour=hour, minute=minute)))

    def test_camera_words_mark_inside_or_outside(self):
        self.assertEqual(camera_premises(self.office)[0], "inside")
        self.assertEqual(camera_premises(self.yard)[0], "outside")
        self.assertEqual(camera_premises(self.plain)[1], "Camera premises not marked")

    def test_later_camera_sighting_is_last_seen(self):
        AttendanceSighting.objects.create(
            staff=self.staff,
            seen_at=self._at(9, 5),
            source=AttendanceSighting.SOURCE_ACCESS,
            kind=AttendanceSighting.KIND_ENTRANCE,
            place="Facial access control",
            fingerprint="access:test:1",
        )
        person = JourneyPerson.objects.create(code="PJ-TEST-1", staff=self.staff, display_name="Seen Staff")
        event = JourneyEvent.objects.create(
            journey_person=person,
            event_type="staff_recognized",
            camera=self.yard,
            snapshot_path="/media/journey_snapshots/seen.jpg",
        )
        JourneyEvent.objects.filter(pk=event.pk).update(created_at=self._at(11, 20))

        last = last_sighting_for_record(self.record)
        self.assertIsNotNone(last)
        self.assertEqual(last["source"], "cctv")
        self.assertEqual(last["camera"], "Outdoor parking · Ch 4")
        self.assertEqual(last["premises"], "outside")
        self.assertEqual(last["premises_label"], "Outside office premises")
        self.assertIn("seen.jpg", last["image"])

        day = build_attendance_day(self.record)
        self.assertEqual(day["last_seen"]["camera"], "Outdoor parking · Ch 4")
        self.assertEqual(day["last_seen"]["premises_label"], "Outside office premises")

    def test_access_only_last_seen_is_office_entrance(self):
        AttendanceSighting.objects.create(
            staff=self.staff,
            seen_at=self._at(9, 5),
            source=AttendanceSighting.SOURCE_ACCESS,
            kind=AttendanceSighting.KIND_ENTRANCE,
            place="Facial access control",
            fingerprint="access:test:2",
        )
        last = last_sighting_for_record(self.record)
        self.assertEqual(last["source"], "access")
        self.assertEqual(last["camera"], "Facial access control")
        self.assertEqual(last["premises_label"], "Office entrance")

    def test_a_page_of_records_uses_a_fixed_number_of_queries(self):
        person = JourneyPerson.objects.create(code="PJ-TEST-2", staff=self.staff, display_name="Seen Staff")
        records = [self.record]
        for offset in range(1, 6):
            day = self.day - timezone.timedelta(days=offset)
            records.append(Attendance.objects.create(staff=self.staff, date=day, source=Attendance.SOURCE_ACCESS))
            event = JourneyEvent.objects.create(journey_person=person, event_type="staff_recognized", camera=self.office)
            at = timezone.make_aware(datetime.combine(day, datetime.min.time().replace(hour=10)))
            JourneyEvent.objects.filter(pk=event.pk).update(created_at=at)
        records = list(Attendance.objects.filter(pk__in=[r.pk for r in records]).select_related("staff", "user"))
        with self.assertNumQueries(3):  # door scans, journey events, detections
            found = last_sightings_for(records)
        self.assertIsNone(found[self.record.pk])
        older = [r for r in records if r.pk != self.record.pk]
        for record in older:
            self.assertEqual(found[record.pk]["camera"], "Office corridor · Ch 2")
