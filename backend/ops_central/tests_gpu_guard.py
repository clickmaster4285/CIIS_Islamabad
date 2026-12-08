"""GPU load guard: hard limit, sustained-overload shedding, pinning, alerts, API."""

from unittest import mock

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from cameras.models import Camera, Nvr, Site
from ops_central import gpu_guard
from ops_central.distribution import assign_camera_to_server, preview_auto_distribute
from ops_central.models import GpuLoadAlert, GpuLoadAlertKind, RemoteServer
from users.models import User


def _user(username, role):
    return User.objects.create_user(username=username, password="pass12345", role=role, phone="0300")


def _metrics(mem_used=10_000, mem_total=24_000, util=50, ram=40, connected=10, starved=0):
    return {
        "summary": {"cameras_connected": connected, "cameras_starved": starved},
        "system": {
            "gpu": {"util_pct": util, "mem_used_mb": mem_used, "mem_total_mb": mem_total},
            "host": {"ram_pct": ram},
        },
    }


OVERLOADED = _metrics(mem_used=23_500)
HEALTHY = _metrics()


@override_settings(GPU_GUARD_STRIKES=3, GPU_GUARD_COOLDOWN_SEC=0, GPU_GUARD_SHED_FRACTION=0.10)
class GpuGuardTests(TestCase):
    def setUp(self):
        site = Site.objects.create(code="ISB-T", name="Islamabad test")
        self.nvr = Nvr.objects.create(site=site, name="NVR T", ip_address="10.0.0.9", password="x")
        self.server = RemoteServer.objects.create(name="GPU0", ml_base_url="http://ml-node:8100", max_cameras=40)
        self.cams = [self._cam(i) for i in range(1, 21)]
        gpu_guard._states.clear()
        for target in ("ml.camera_sync.route_camera_to_ml_server", "ops_central.gpu_guard._notify"):
            p = mock.patch(target, return_value={"registered": True, "warnings": []})
            p.start()
            self.addCleanup(p.stop)

    def _cam(self, ch, server="default", pinned=False):
        return Camera.objects.create(
            nvr=self.nvr,
            name=f"Cam {ch}",
            code=f"c{ch}",
            channel=ch,
            ml_server=self.server if server == "default" else server,
            gpu_pinned=pinned,
        )

    def _assigned(self):
        return Camera.objects.filter(ml_server=self.server).count()

    # ——— metrics evaluation

    def test_reasons(self):
        self.assertEqual(gpu_guard.overload_reasons(HEALTHY), [])
        self.assertIn("GPU memory", gpu_guard.overload_reasons(OVERLOADED)[0])
        self.assertIn("RAM", gpu_guard.overload_reasons(_metrics(ram=95))[0])
        # Busy GPU alone is fine; busy + starving cameras is overload.
        self.assertEqual(gpu_guard.overload_reasons(_metrics(util=99)), [])
        self.assertTrue(gpu_guard.overload_reasons(_metrics(util=99, starved=5)))
        self.assertEqual(gpu_guard.overload_reasons(None), [])

    # ——— shedding

    def test_short_spike_does_nothing(self):
        gpu_guard.check_server(self.server, fetch=lambda _u: OVERLOADED)
        gpu_guard.check_server(self.server, fetch=lambda _u: OVERLOADED)
        gpu_guard.check_server(self.server, fetch=lambda _u: HEALTHY)
        gpu_guard.check_server(self.server, fetch=lambda _u: OVERLOADED)
        self.assertEqual(self._assigned(), 20)
        self.assertFalse(GpuLoadAlert.objects.exists())

    def test_sustained_overload_sheds_unpinned_newest_and_lowers_limit(self):
        Camera.objects.filter(pk=self.cams[-1].pk).update(gpu_pinned=True)  # newest is pinned
        for _ in range(3):
            gpu_guard.check_server(self.server, fetch=lambda _u: OVERLOADED)
        self.assertEqual(self._assigned(), 18)  # 10% of 20
        removed = Camera.objects.filter(ml_server__isnull=True)
        self.assertEqual(sorted(removed.values_list("channel", flat=True)), [18, 19])  # newest un-pinned
        self.assertTrue(all(c.gpu_offloaded_from_id == self.server.pk for c in removed))
        self.assertTrue(all("overloaded" in c.gpu_offload_reason for c in removed))
        self.server.refresh_from_db()
        self.assertEqual(self.server.max_cameras, 18)
        alert = GpuLoadAlert.objects.get()
        self.assertEqual(alert.kind, GpuLoadAlertKind.OFFLOADED)
        self.assertEqual(len(alert.camera_ids), 2)

    def test_incident_never_sheds_more_than_half(self):
        for _ in range(60):
            gpu_guard.check_server(self.server, fetch=lambda _u: OVERLOADED)
        self.assertEqual(self._assigned(), 10)

    def test_only_pinned_left_alerts_without_removing(self):
        Camera.objects.update(gpu_pinned=True)
        for _ in range(6):
            gpu_guard.check_server(self.server, fetch=lambda _u: OVERLOADED)
        self.assertEqual(self._assigned(), 20)
        self.assertEqual(GpuLoadAlert.objects.filter(kind=GpuLoadAlertKind.PINNED_OVER_CAPACITY).count(), 1)

    @override_settings(GPU_BALANCE_ENABLED=False)  # with balancing on, failover moves them instead
    def test_crash_while_overloaded_sheds(self):
        gpu_guard.check_server(self.server, fetch=lambda _u: OVERLOADED)
        for _ in range(3):
            gpu_guard.check_server(self.server, fetch=lambda _u: None)
        self.assertEqual(self._assigned(), 18)

    def test_unreachable_without_overload_does_nothing(self):
        for _ in range(5):
            gpu_guard.check_server(self.server, fetch=lambda _u: None)
        self.assertEqual(self._assigned(), 20)

    def test_hard_limit_removes_extra_immediately(self):
        RemoteServer.objects.filter(pk=self.server.pk).update(max_cameras=15)
        self.server.refresh_from_db()
        gpu_guard.check_server(self.server, fetch=lambda _u: HEALTHY)
        self.assertEqual(self._assigned(), 15)
        self.assertEqual(GpuLoadAlert.objects.get().kind, GpuLoadAlertKind.OFFLOADED)

    # ——— pinning / assignment

    def test_pin_restores_offloaded_camera_and_bumps_unpinned(self):
        RemoteServer.objects.filter(pk=self.server.pk).update(max_cameras=19)
        self.server.refresh_from_db()
        gpu_guard.enforce_hard_limit(self.server)
        off = Camera.objects.get(ml_server__isnull=True)
        result = gpu_guard.set_camera_pinned(off.pk, True)
        self.assertTrue(result["restored"])
        off.refresh_from_db()
        self.assertEqual(off.ml_server_id, self.server.pk)
        self.assertIsNone(off.gpu_offloaded_from_id)
        self.assertEqual(self._assigned(), 19)
        bumped = Camera.objects.get(ml_server__isnull=True)
        self.assertEqual(bumped.gpu_offloaded_from_id, self.server.pk)
        self.assertTrue(GpuLoadAlert.objects.filter(kind=GpuLoadAlertKind.EVICTED_FOR_PINNED).exists())

    def test_unpinned_cannot_join_full_server(self):
        RemoteServer.objects.filter(pk=self.server.pk).update(max_cameras=20)
        extra = self._cam(30, server=None)
        with self.assertRaises(ValueError):
            assign_camera_to_server(extra.pk, self.server.pk)

    def test_auto_distribute_never_overfills(self):
        RemoteServer.objects.filter(pk=self.server.pk).update(max_cameras=10)
        Camera.objects.update(ml_server=None)
        plan = preview_auto_distribute()
        self.assertEqual(plan["recommended"][0]["camera_count"], 10)
        self.assertEqual(plan["unplaced_count"], 10)

    # ——— API

    def test_api_roles_pin_and_alerts(self):
        client = APIClient()
        client.force_authenticate(_user("guard1", "GUARD"))
        self.assertEqual(client.post("/api/ops/distribution/pin/", {"camera_id": self.cams[0].pk}).status_code, 403)
        self.assertEqual(client.get("/api/ops/gpu-alerts/").status_code, 403)

        client.force_authenticate(_user("itadmin1", "IT_ADMIN"))
        resp = client.post("/api/ops/distribution/pin/", {"camera_id": self.cams[0].pk, "pinned": True}, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["camera"]["gpu_pinned"])

        gpu_guard.create_alert(self.server, GpuLoadAlertKind.OFFLOADED, "test", cameras=[self.cams[1]])
        data = client.get("/api/ops/gpu-alerts/").json()
        self.assertEqual(data["open_count"], 1)
        aid = data["results"][0]["id"]
        self.assertEqual(client.post(f"/api/ops/gpu-alerts/{aid}/acknowledge/").status_code, 200)
        self.assertEqual(client.get("/api/ops/gpu-alerts/").json()["open_count"], 0)


class ServerLoadApiTests(TestCase):
    def setUp(self):
        self.server = RemoteServer.objects.create(name="GPU0", ml_base_url="http://ml-node:8100", max_cameras=25)
        RemoteServer.objects.create(name="GPU1", ml_base_url="http://ml-node-2:8100")

    def _get(self, role):
        client = APIClient()
        client.force_authenticate(_user(f"u-{role}", role))
        return client.get("/api/ops/servers/load/")

    def test_only_it_superadmin(self):
        self.assertEqual(self._get("GUARD").status_code, 403)

    def test_reports_each_server_with_levels(self):
        def fake(url):
            return OVERLOADED if "ml-node:8100" in url else None

        with mock.patch("ops_central.gpu_guard.fetch_metrics", side_effect=fake):
            data = self._get("IT_SUPERADMIN").json()
        rows = {r["name"]: r for r in data["servers"]}
        self.assertEqual(rows["GPU0"]["status"], "overloaded")
        self.assertEqual(rows["GPU0"]["levels"]["gpu_mem"], "critical")
        self.assertEqual(rows["GPU0"]["gpu"]["mem_pct"], 97.9)
        self.assertEqual(rows["GPU1"]["status"], "unreachable")
        self.assertFalse(rows["GPU1"]["reachable"])
        self.assertEqual(data["limits"]["gpu_mem_pct"], 92.0)


@override_settings(GPU_GUARD_STRIKES=1, GPU_GUARD_COOLDOWN_SEC=0)
class CameraGpuEventTests(TestCase):
    def setUp(self):
        from ops_central.models import CameraGpuEvent

        self.Event = CameraGpuEvent
        site = Site.objects.create(code="EV-T", name="Events test")
        self.nvr = Nvr.objects.create(site=site, name="NVR E", ip_address="10.0.0.7", password="x")
        self.server = RemoteServer.objects.create(
            name="GPU0", ml_base_url="http://ml-node:8100", max_cameras=40, gpu="GPU 0 · RTX 3060 Ti", gpu_device=0
        )
        self.other = RemoteServer.objects.create(name="GPU1", ml_base_url="http://ml-node-2:8100", max_cameras=40)
        self.cams = [
            Camera.objects.create(nvr=self.nvr, name=f"Cam {i}", code=f"e{i}", channel=i, ml_server=self.server)
            for i in range(1, 11)
        ]
        gpu_guard._states.clear()
        for target in ("ml.camera_sync.route_camera_to_ml_server", "ops_central.gpu_guard._notify"):
            p = mock.patch(target, return_value={"registered": True, "warnings": []})
            p.start()
            self.addCleanup(p.stop)
        self.admin = _user("itsa-ev", "IT_SUPERADMIN")

    def test_guard_removal_is_logged_with_gpu_reason_and_numbers(self):
        gpu_guard.check_server(self.server, fetch=lambda _u: OVERLOADED)
        ev = self.Event.objects.get(action="offloaded")
        self.assertEqual(ev.camera_id, self.cams[-1].pk)
        self.assertEqual(ev.server_id, self.server.pk)
        self.assertEqual(ev.gpu_label, "GPU 0 · RTX 3060 Ti")
        self.assertEqual(ev.trigger, "guard_overload")
        self.assertIn("GPU memory", ev.reason)
        self.assertEqual(ev.metrics["gpu_mem_used_mb"], 23_500)
        self.assertEqual(ev.actor_name, "GPU load guard")
        self.assertEqual(ev.cameras_on_server, 9)

    def test_limit_pin_restore_and_eviction_are_logged(self):
        RemoteServer.objects.filter(pk=self.server.pk).update(max_cameras=9)
        self.server.refresh_from_db()
        gpu_guard.enforce_hard_limit(self.server)
        off = self.Event.objects.get(action="offloaded")
        self.assertEqual(off.trigger, "guard_limit")

        gpu_guard.set_camera_pinned(off.camera_id, True, self.admin)
        actions = list(self.Event.objects.order_by("id").values_list("action", "trigger", "actor_name"))
        self.assertEqual([a for a, _t, _n in actions], ["offloaded", "pinned", "restored", "evicted"])
        restored = self.Event.objects.get(action="restored")
        self.assertIn("Back on its GPU", restored.reason)
        self.assertEqual(restored.actor_name, self.admin.username)
        self.assertEqual(self.Event.objects.get(action="evicted").trigger, "pinned_camera")

    def test_manual_move_and_unassign_are_logged(self):
        assign_camera_to_server(self.cams[0].pk, self.other.pk, actor=self.admin)
        assign_camera_to_server(self.cams[0].pk, None, actor=self.admin)
        moved = self.Event.objects.get(action="moved")
        self.assertEqual((moved.server_id, moved.other_server_id), (self.other.pk, self.server.pk))
        self.assertEqual(self.Event.objects.get(action="unassigned").server_id, self.other.pk)

    def test_overview_and_history_api(self):
        gpu_guard.check_server(self.server, fetch=lambda _u: OVERLOADED)
        client = APIClient()
        client.force_authenticate(self.admin)
        with mock.patch("ops_central.gpu_guard.fetch_metrics", return_value=HEALTHY):
            data = client.get(f"/api/ops/servers/{self.server.pk}/overview/").json()
        self.assertEqual(len(data["cameras"]), 9)
        self.assertEqual(len(data["offloaded"]), 1)
        self.assertEqual(data["stats"]["removed_24h"], 1)
        self.assertEqual(data["load"]["status"], "ok")

        hist = client.get(f"/api/ops/gpu-events/?server_id={self.server.pk}&action=removals").json()
        self.assertEqual(hist["count"], 1)
        self.assertEqual(hist["results"][0]["trigger_label"], "GPU guard: overload measured")
        self.assertEqual(client.get("/api/ops/gpu-events/?server_id=x").status_code, 400)


@override_settings(GPU_GUARD_STRIKES=1, GPU_GUARD_COOLDOWN_SEC=0)
class ForeignGpuMemoryTests(TestCase):
    """Memory held by other programs on the GPU must not make the guard remove cameras."""

    def setUp(self):
        site = Site.objects.create(code="FM-T", name="Foreign mem test")
        nvr = Nvr.objects.create(site=site, name="NVR F", ip_address="10.0.0.6", password="x")
        self.server = RemoteServer.objects.create(name="GPU0", ml_base_url="http://ml-node:8100", max_cameras=25)
        for i in range(1, 5):
            Camera.objects.create(nvr=nvr, name=f"F{i}", code=f"f{i}", channel=i, ml_server=self.server)
        gpu_guard._states.clear()
        for target in ("ml.camera_sync.route_camera_to_ml_server", "ops_central.gpu_guard._notify"):
            p = mock.patch(target, return_value={"registered": True, "warnings": []})
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def _m(ml, other):
        data = _metrics(mem_used=ml + other, mem_total=16_000)
        data["system"]["gpu"].update({"ml_mem_mb": ml, "other_mem_mb": other, "other_process_count": 20})
        return data

    def test_other_programs_filling_gpu_alerts_but_removes_nothing(self):
        data = self._m(ml=4_900, other=9_900)  # the .250 GPU 0 case: 93% full, mostly ffmpeg
        for _ in range(5):
            gpu_guard.check_server(self.server, fetch=lambda _u: data)
        self.assertEqual(Camera.objects.filter(ml_server=self.server).count(), 4)
        self.assertEqual(gpu_guard.overload_reasons(data), [])
        alerts = GpuLoadAlert.objects.filter(kind=GpuLoadAlertKind.FOREIGN_MEMORY)
        self.assertEqual(alerts.count(), 1)  # deduplicated
        self.assertIn("other program", alerts.get().reason)
        self.server.refresh_from_db()
        self.assertEqual(self.server.max_cameras, 25)

    def test_ml_service_filling_gpu_still_sheds(self):
        data = self._m(ml=12_000, other=2_800)
        gpu_guard.check_server(self.server, fetch=lambda _u: data)
        self.assertEqual(Camera.objects.filter(ml_server=self.server).count(), 3)

    def test_old_ml_build_without_split_keeps_old_behaviour(self):
        gpu_guard.check_server(self.server, fetch=lambda _u: _metrics(mem_used=15_000, mem_total=16_000))
        self.assertEqual(Camera.objects.filter(ml_server=self.server).count(), 3)
