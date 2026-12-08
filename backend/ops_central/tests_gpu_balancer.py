"""GPU balancer: overload moves, failover, placement of waiting cameras, even spread."""

from unittest import mock

from django.test import TestCase, override_settings

from cameras.models import Camera, Nvr, Site
from ops_central import gpu_balancer, gpu_guard
from ops_central.models import CameraGpuEvent, GpuLoadAlert, GpuLoadAlertKind, RemoteServer


def _metrics(mem_used=10_000, mem_total=24_000):
    return {
        "summary": {"cameras_connected": 5, "cameras_starved": 0},
        "system": {"gpu": {"util_pct": 50, "mem_used_mb": mem_used, "mem_total_mb": mem_total}, "host": {"ram_pct": 40}},
    }


HEALTHY = _metrics()
OVERLOADED = _metrics(mem_used=23_500)


@override_settings(
    GPU_BALANCE_ENABLED=True,
    GPU_BALANCE_COOLDOWN_SEC=0,
    GPU_BALANCE_MAX_MOVES=50,
    GPU_FAILOVER_AFTER_SEC=20,
    GPU_GUARD_STRIKES=1,
    GPU_GUARD_COOLDOWN_SEC=0,
    GPU_GUARD_SHED_FRACTION=0.10,
)
class GpuBalancerTests(TestCase):
    def setUp(self):
        site = Site.objects.create(code="BAL-T", name="Balance test")
        self.nvr = Nvr.objects.create(site=site, name="NVR B", ip_address="10.0.0.8", password="x")
        self.a = RemoteServer.objects.create(name="A", ml_base_url="http://a:8100", max_cameras=25)
        self.b = RemoteServer.objects.create(name="B", ml_base_url="http://b:8100", max_cameras=25)
        self.c = RemoteServer.objects.create(name="C", ml_base_url="http://c:8100", max_cameras=25)
        self.health = {"http://a:8100": HEALTHY, "http://b:8100": HEALTHY, "http://c:8100": HEALTHY}
        self.ch = 0
        gpu_guard._states.clear()
        gpu_balancer._last_round_at = 0.0
        for target in ("ml.camera_sync.route_camera_to_ml_server", "ops_central.gpu_guard._notify"):
            p = mock.patch(target, return_value={"registered": True, "warnings": []})
            p.start()
            self.addCleanup(p.stop)
        self.clock = 1000.0
        p = mock.patch("ops_central.gpu_guard.time.monotonic", side_effect=lambda: self.clock)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("ops_central.gpu_balancer.time.monotonic", side_effect=lambda: self.clock)
        p.start()
        self.addCleanup(p.stop)

    def _cams(self, server, n, pinned=False):
        out = []
        for _ in range(n):
            self.ch += 1
            out.append(
                Camera.objects.create(
                    nvr=self.nvr, name=f"Cam {self.ch}", code=f"b{self.ch}", channel=self.ch,
                    ml_server=server, gpu_pinned=pinned,
                )
            )
        return out

    def _count(self, server):
        return Camera.objects.filter(ml_server=server).count()

    def _round(self, seconds=20):
        gpu_guard.check_once(fetch=lambda url: self.health.get(url.rstrip("/")))
        self.clock += seconds

    def test_uneven_load_evens_out_and_settles(self):
        self._cams(self.a, 15)
        self._cams(self.b, 8)
        self._cams(self.c, 4)
        for _ in range(5):
            self._round()
        counts = sorted([self._count(self.a), self._count(self.b), self._count(self.c)])
        self.assertEqual(counts, [9, 9, 9])
        moves = CameraGpuEvent.objects.filter(trigger="guard_balance").count()
        for _ in range(5):
            self._round()
        self.assertEqual(CameraGpuEvent.objects.filter(trigger="guard_balance").count(), moves)  # no ping-pong

    def test_capacity_weighted_lower_limit_gets_fewer(self):
        RemoteServer.objects.filter(pk=self.a.pk).update(max_cameras=10)
        RemoteServer.objects.filter(pk=self.c.pk).update(is_active=False)
        self._cams(self.a, 10)
        self._cams(self.b, 0)
        for _ in range(10):
            self._round()
        # load a: 10 limit, b: 25 -> roughly 3 vs 7
        self.assertLessEqual(self._count(self.a), 4)
        self.assertEqual(self._count(self.a) + self._count(self.b), 10)

    def test_pinned_cameras_are_not_balanced(self):
        self._cams(self.a, 12, pinned=True)
        for _ in range(4):
            self._round()
        self.assertEqual(self._count(self.a), 12)

    def test_dead_server_cameras_spread_over_the_others(self):
        self._cams(self.a, 6)
        pinned = self._cams(self.a, 1, pinned=True)[0]
        self._cams(self.b, 7)
        self._cams(self.c, 6)
        self._round()
        self.health["http://a:8100"] = None
        self._round()  # first miss: nothing yet
        self.assertEqual(self._count(self.a), 7)
        self._round()
        self._round()  # silent >= 20 s -> failover
        self.assertEqual(self._count(self.a), 0)
        self.assertEqual(self._count(self.b) + self._count(self.c), 20)
        self.assertLessEqual(abs(self._count(self.b) - self._count(self.c)), 1)
        pinned.refresh_from_db()
        self.assertIsNotNone(pinned.ml_server_id)  # pinned camera keeps running elsewhere
        self.assertTrue(GpuLoadAlert.objects.filter(kind=GpuLoadAlertKind.FAILOVER, server=self.a).exists())
        # Server comes back: the balancer refills it
        self.health["http://a:8100"] = HEALTHY
        for _ in range(10):
            self._round()
        self.assertGreaterEqual(self._count(self.a), 5)

    def test_failover_never_overfills(self):
        RemoteServer.objects.filter(pk__in=[self.b.pk, self.c.pk]).update(max_cameras=6)
        self._cams(self.a, 10)
        self._cams(self.b, 5)
        self._cams(self.c, 5)
        self._round()
        self.health["http://a:8100"] = None
        for _ in range(4):
            self._round()
        self.assertEqual(self._count(self.b), 6)
        self.assertEqual(self._count(self.c), 6)
        self.assertEqual(self._count(self.a), 8)  # no room left anywhere: stays put
        self.assertIn("no other GPU has room", GpuLoadAlert.objects.filter(kind=GpuLoadAlertKind.FAILOVER).first().reason)

    def test_overloaded_gpu_moves_cameras_instead_of_stopping_them(self):
        self._cams(self.a, 20)
        self._cams(self.b, 2)
        self._cams(self.c, 2)
        self._round()
        self.health["http://a:8100"] = OVERLOADED
        self._round()
        self.assertEqual(Camera.objects.filter(ml_server__isnull=True).count(), 0)  # nothing stopped
        self.assertLess(self._count(self.a), 20)
        self.assertTrue(GpuLoadAlert.objects.filter(kind=GpuLoadAlertKind.MOVED, server=self.a).exists())
        # The overloaded server is not used as a target while overloaded
        self.assertFalse(gpu_balancer.is_healthy(self.a))

    def test_waiting_cameras_are_placed_but_admin_unassigned_stay_out(self):
        from ops_central.distribution import assign_camera_to_server

        self._cams(self.a, 3)
        new = self._cams(None, 2)
        kept_out = self._cams(self.b, 1)[0]
        assign_camera_to_server(kept_out.pk, None, enforce_capacity=False)  # admin unassigns on purpose
        self._round()
        for cam in new:
            cam.refresh_from_db()
            self.assertIsNotNone(cam.ml_server_id)
        kept_out.refresh_from_db()
        self.assertIsNone(kept_out.ml_server_id)
