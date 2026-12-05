"""Deleting sites / NVRs / cameras: locks the cameras first, removes child rows, never a bare 500."""

from unittest import mock

from django.db import IntegrityError
from django.test import TestCase
from rest_framework.test import APIClient

from camera_health.models import CameraHealthSnapshot
from cameras.models import Camera, Nvr, Site
from users.models import User


class DeleteTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(code="DEL-T", name="Delete test")
        self.nvr = Nvr.objects.create(site=self.site, name="NVR D", ip_address="10.0.0.5", password="x")
        self.cams = [Camera.objects.create(nvr=self.nvr, name=f"C{i}", code=f"d{i}", channel=i) for i in (1, 2)]
        for cam in self.cams:
            CameraHealthSnapshot.objects.create(camera=cam)
        self.client = APIClient()
        self.client.force_authenticate(
            User.objects.create_user(username="itsa-del", password="pass12345", role="IT_SUPERADMIN", phone="0300")
        )

    def test_delete_nvr_removes_cameras_and_their_rows(self):
        with mock.patch("cameras.signals.threading.Thread"):
            resp = self.client.delete(f"/api/nvrs/{self.nvr.pk}/")
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(Camera.objects.filter(pk__in=[c.pk for c in self.cams]).exists())
        self.assertFalse(CameraHealthSnapshot.objects.exists())

    def test_delete_site_and_camera(self):
        with mock.patch("cameras.signals.threading.Thread"):
            self.assertEqual(self.client.delete(f"/api/cameras/{self.cams[0].pk}/").status_code, 204)
            self.assertEqual(self.client.delete(f"/api/sites/{self.site.pk}/").status_code, 204)
        self.assertFalse(Camera.objects.exists())

    def test_cameras_are_locked_before_delete(self):
        from django.db.models.query import QuerySet

        locked = []
        real = QuerySet.select_for_update

        def spy(qs, *a, **kw):
            if qs.model is Camera:
                locked.append(sorted(qs.values_list("pk", flat=True)))
            return real(qs, *a, **kw)

        with mock.patch.object(QuerySet, "select_for_update", autospec=True, side_effect=spy), mock.patch(
            "cameras.signals.threading.Thread"
        ):
            self.assertEqual(self.client.delete(f"/api/nvrs/{self.nvr.pk}/").status_code, 204)
        self.assertEqual(locked, [sorted(c.pk for c in self.cams)])

    def test_conflict_is_a_clear_409_and_nothing_is_deleted(self):
        with mock.patch.object(Nvr, "delete", side_effect=IntegrityError("fk violation")):
            resp = self.client.delete(f"/api/nvrs/{self.nvr.pk}/")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("try again", resp.json()["detail"])
        self.assertTrue(Nvr.objects.filter(pk=self.nvr.pk).exists())
