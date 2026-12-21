"""One physical camera (same IP behind the NVR channel) is saved only once, across all NVRs."""

from unittest import mock

from django.test import TestCase
from rest_framework.test import APIClient

from cameras.models import Camera, Nvr, Site
from cameras.nvr_discovery import sync_nvr_cameras
from users.models import User


def _channels(mapping):
    return [{"channel": ch, "name": f"Cam {ch}", "online": True, "ip": ip} for ch, ip in mapping.items()]


class DuplicateCameraTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(code="DUP-T", name="Duplicate test")
        self.nvr1 = Nvr.objects.create(site=self.site, name="NVR 1", ip_address="10.0.0.1", password="x")
        self.nvr2 = Nvr.objects.create(site=self.site, name="NVR 2", ip_address="10.0.0.2", password="x")
        self.layout = {
            self.nvr1.pk: _channels({1: "10.1.0.1", 2: "10.1.0.2"}),
            # Backup NVR records camera .1 again, plus its own camera .3 twice (ch3 and ch4)
            self.nvr2.pk: _channels({1: "10.1.0.1", 3: "10.1.0.3", 4: "10.1.0.3"}),
        }
        patcher = mock.patch(
            "cameras.nvr_discovery.discover_nvr_channels", side_effect=lambda nvr: self.layout[nvr.pk]
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        for target in ("cameras.signals._schedule_ml_camera_sync", "cameras.signals.threading.Thread"):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)

    def test_sync_skips_camera_already_added_from_another_nvr_or_channel(self):
        sync_nvr_cameras(self.nvr1)
        result = sync_nvr_cameras(self.nvr2)
        self.assertEqual([c.channel for c in result["created"]], [3])
        self.assertEqual(sorted(d["channel"] for d in result["duplicate_channels"]), [1, 4])
        self.assertEqual(Camera.objects.count(), 3)
        self.assertEqual(Camera.objects.filter(device_ip="10.1.0.1").count(), 1)

    def test_old_cameras_without_ip_are_backfilled_before_checking(self):
        # Saved before device_ip existed
        Camera.objects.create(nvr=self.nvr1, name="Old", code="old1", channel=1)
        result = sync_nvr_cameras(self.nvr2)
        self.assertEqual(Camera.objects.get(code="old1").device_ip, "10.1.0.1")
        self.assertIn(1, [d["channel"] for d in result["duplicate_channels"]])

    def test_manual_add_of_duplicate_is_rejected(self):
        sync_nvr_cameras(self.nvr1)
        client = APIClient()
        client.force_authenticate(
            User.objects.create_user(username="itsa-dup", password="pass12345", role="IT_SUPERADMIN", phone="0300")
        )
        resp = client.post("/api/cameras/", {"nvr": self.nvr2.pk, "channel": 1, "name": "Copy"}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("already added", str(resp.data))
        resp = client.post("/api/cameras/", {"nvr": self.nvr2.pk, "channel": 3, "name": "New"}, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(Camera.objects.get(nvr=self.nvr2, channel=3).device_ip, "10.1.0.3")

    def test_bulk_add_skips_duplicates(self):
        sync_nvr_cameras(self.nvr1)
        client = APIClient()
        client.force_authenticate(
            User.objects.create_user(username="itsa-dup2", password="pass12345", role="IT_SUPERADMIN", phone="0300")
        )
        resp = client.post(f"/api/nvrs/{self.nvr2.pk}/bulk-cameras/", {"channel_count": 4}, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(sorted(d["channel"] for d in resp.data["duplicate_channels"]), [1, 4])
        # ch2 does not exist on NVR 2: not added (the app must never show more cameras than the NVR)
        self.assertEqual(resp.data["not_on_nvr_channels"], [2])
        self.assertEqual(sorted(Camera.objects.filter(nvr=self.nvr2).values_list("channel", flat=True)), [3])
