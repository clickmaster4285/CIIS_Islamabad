"""NVR auto-sync: new channels are added, moved cameras follow, removed/offline ones alert."""

from unittest import mock

from django.test import TestCase, override_settings

from cameras import nvr_auto_sync
from cameras.models import Camera, CameraOfflineAlert, CameraStatus, Nvr, Site
from cameras.nvr_discovery import NvrDiscoveryError, sync_nvr_cameras


def _ch(ch, ip, online=True):
    return {"channel": ch, "name": f"Cam {ch}", "online": online, "ip": ip}


@override_settings(NVR_AUTO_SYNC_REMOVED_CHECKS=2)
class NvrAutoSyncTests(TestCase):
    def setUp(self):
        site = Site.objects.create(code="ISB-T", name="Auto sync test")
        self.nvr2 = Nvr.objects.create(site=site, name="NVR 2", ip_address="10.0.0.2", password="x")
        self.nvr3 = Nvr.objects.create(site=site, name="NVR 3", ip_address="10.0.0.3", password="x")
        self.layout = {
            self.nvr2.pk: [_ch(6, "10.1.0.101"), _ch(7, "10.1.0.107")],
            self.nvr3.pk: [_ch(2, "10.1.0.177")],
        }

        def discover(nvr):
            rows = self.layout.get(nvr.pk)
            if rows is None:
                raise NvrDiscoveryError("unreachable")
            return list(rows)

        for target, kwargs in (
            ("cameras.nvr_discovery.discover_nvr_channels", {"side_effect": discover}),
            ("cameras.signals._schedule_ml_camera_sync", {}),
            ("cameras.signals.threading.Thread", {}),
            ("cameras.nvr_auto_sync._notify", {}),
        ):
            p = mock.patch(target, **kwargs)
            p.start()
            self.addCleanup(p.stop)
        nvr_auto_sync._missing.clear()
        nvr_auto_sync.sync_once()

    def test_new_channel_on_nvr_is_added(self):
        self.assertEqual(Camera.objects.count(), 3)
        self.layout[self.nvr3.pk].append(_ch(5, "10.1.0.146"))
        out = nvr_auto_sync.sync_once()
        self.assertEqual(out["added"], 1)
        self.assertTrue(Camera.objects.filter(nvr=self.nvr3, channel=5, device_ip="10.1.0.146").exists())

    def test_camera_carries_the_name_set_on_the_nvr(self):
        cam = Camera.objects.get(device_ip="10.1.0.101")
        row = self.layout[self.nvr2.pk][0]
        for on_nvr, expected, renamed in (("6W-03", "6W-03", 1), ("6W-03", "6W-03", 0), ("Channel 6", "6W-03", 0)):
            row["name"] = on_nvr  # "Channel 6": the NVR gave no name
            with mock.patch.object(Camera, "save") as save:
                self.assertEqual(nvr_auto_sync.sync_once()["renamed"], renamed)
            save.assert_not_called()
            cam.refresh_from_db()
            self.assertEqual(cam.name, expected)

    def test_quick_name_check_changes_only_names(self):
        cam = Camera.objects.get(device_ip="10.1.0.101")
        row = self.layout[self.nvr2.pk][0]
        row.update(name="Main Gate", online=False)
        before = Camera.objects.count()
        self.layout[self.nvr3.pk].append(_ch(9, "10.1.0.199"))  # new channel: left to the full pass
        self.assertEqual(nvr_auto_sync.refresh_names(), 1)
        cam.refresh_from_db()
        self.assertEqual((cam.name, Camera.objects.count()), ("Main Gate", before))
        self.assertFalse(CameraOfflineAlert.objects.exists())
        row.update(name="Other camera", ip="10.1.0.222")  # a different camera on this channel
        self.assertEqual(nvr_auto_sync.refresh_names(), 0)

    def test_camera_moved_to_another_nvr_keeps_its_record(self):
        cam = Camera.objects.get(device_ip="10.1.0.101")
        # Moved: NVR 2 still lists it on channel 6 but offline; NVR 3 has it live on channel 1.
        self.layout[self.nvr2.pk] = [_ch(6, "10.1.0.101", online=False), _ch(7, "10.1.0.107")]
        self.layout[self.nvr3.pk] = [_ch(1, "10.1.0.101"), _ch(2, "10.1.0.177")]
        out = nvr_auto_sync.sync_once()
        self.assertEqual(out["moved"], 1)
        cam.refresh_from_db()
        self.assertEqual((cam.nvr_id, cam.channel), (self.nvr3.pk, 1))
        self.assertEqual(Camera.objects.filter(device_ip="10.1.0.101").count(), 1)
        # Next pass: NVR 2 still lists the old channel; it must not move back or duplicate.
        out = nvr_auto_sync.sync_once()
        self.assertEqual((out["moved"], out["added"]), (0, 0))

    def test_manual_fetch_moves_camera_gone_from_old_nvr(self):
        cam = Camera.objects.get(device_ip="10.1.0.101")
        self.layout[self.nvr2.pk] = [_ch(7, "10.1.0.107")]
        self.layout[self.nvr3.pk] = [_ch(1, "10.1.0.101"), _ch(2, "10.1.0.177")]
        result = sync_nvr_cameras(self.nvr3)
        self.assertEqual([m["camera_id"] for m in result["moved"]], [cam.pk])
        self.assertEqual(result["duplicate_channels"], [])

    def test_backup_nvr_with_same_live_camera_stays_duplicate(self):
        self.layout[self.nvr3.pk] = [_ch(1, "10.1.0.101"), _ch(2, "10.1.0.177")]
        out = nvr_auto_sync.sync_once()
        self.assertEqual((out["moved"], out["added"]), (0, 0))
        self.assertEqual(Camera.objects.get(device_ip="10.1.0.101").nvr_id, self.nvr2.pk)

    def test_removed_channel_alerts_after_two_reads_and_clears_when_back(self):
        cam = Camera.objects.get(nvr=self.nvr2, channel=7)
        self.layout[self.nvr2.pk] = [_ch(6, "10.1.0.101")]
        nvr_auto_sync.sync_once()
        self.assertFalse(CameraOfflineAlert.objects.filter(camera=cam).exists())  # one read: wait
        out = nvr_auto_sync.sync_once()
        self.assertEqual((out["opened"], out["retired"]), (1, 1))
        cam.refresh_from_db()
        self.assertEqual(cam.status, CameraStatus.OFFLINE)
        self.assertFalse(cam.is_active)  # NVR count now matches the NVR
        self.assertEqual(self.nvr2.cameras.filter(is_active=True).count(), 1)
        alert = CameraOfflineAlert.objects.get(camera=cam)
        self.assertTrue(alert.reason.startswith(nvr_auto_sync.REMOVED_PREFIX))

        self.layout[self.nvr2.pk] = [_ch(6, "10.1.0.101"), _ch(7, "10.1.0.107")]
        out = nvr_auto_sync.sync_once()
        self.assertEqual((out["restored"], out["closed"]), (1, 1))
        cam.refresh_from_db()
        self.assertTrue(cam.is_active)
        self.assertEqual(cam.status, CameraStatus.ONLINE)

    def test_admin_switched_off_camera_is_not_switched_back_on(self):
        cam = Camera.objects.get(nvr=self.nvr2, channel=7)
        cam.is_active = False
        cam.save()
        out = nvr_auto_sync.sync_once()
        self.assertEqual(out["restored"], 0)
        cam.refresh_from_db()
        self.assertFalse(cam.is_active)

    def test_retired_camera_that_reappears_on_another_nvr_comes_back(self):
        cam = Camera.objects.get(device_ip="10.1.0.107")
        self.layout[self.nvr2.pk] = [_ch(6, "10.1.0.101")]
        nvr_auto_sync.sync_once()
        nvr_auto_sync.sync_once()
        cam.refresh_from_db()
        self.assertFalse(cam.is_active)
        self.layout[self.nvr3.pk] = [_ch(2, "10.1.0.177"), _ch(4, "10.1.0.107")]
        out = nvr_auto_sync.sync_once()
        cam.refresh_from_db()
        self.assertEqual((cam.nvr_id, cam.channel, cam.is_active), (self.nvr3.pk, 4, True))
        self.assertEqual((out["moved"], out["added"]), (1, 0))

    def test_nvr_reports_camera_offline(self):
        cam = Camera.objects.get(nvr=self.nvr3, channel=2)
        self.layout[self.nvr3.pk] = [_ch(2, "10.1.0.177", online=False)]
        out = nvr_auto_sync.sync_once()
        self.assertEqual(out["opened"], 1)
        cam.refresh_from_db()
        self.assertEqual(cam.status, CameraStatus.OFFLINE)

    def test_unreadable_nvr_removes_nothing(self):
        del self.layout[self.nvr2.pk]
        for _ in range(3):
            out = nvr_auto_sync.sync_once()
        # Every active NVR without a fake layout is unreadable (incl. any seeded by migrations).
        expected = Nvr.objects.filter(is_active=True).exclude(pk__in=list(self.layout)).count()
        self.assertEqual(out["unreadable"], expected)
        self.assertEqual(Camera.objects.filter(nvr=self.nvr2).count(), 2)
        self.assertFalse(CameraOfflineAlert.objects.filter(camera__nvr=self.nvr2).exists())

    def test_ml_offline_monitor_keeps_removed_reason(self):
        from cameras import offline_monitor

        cam = Camera.objects.get(nvr=self.nvr2, channel=7)
        self.layout[self.nvr2.pk] = [_ch(6, "10.1.0.101")]
        nvr_auto_sync.sync_once()
        nvr_auto_sync.sync_once()
        # Camera not assigned to an ML server: the ML monitor must not close the NVR alert.
        with mock.patch.object(offline_monitor, "_notify"):
            offline_monitor.check_once()
        self.assertTrue(CameraOfflineAlert.objects.get(camera=cam).is_open)
