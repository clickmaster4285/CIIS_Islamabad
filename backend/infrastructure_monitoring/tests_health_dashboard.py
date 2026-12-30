from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from infrastructure_monitoring.models import DeviceStatus, DeviceType, InfraDevice, LaneDevice, LaneRole
from requests_support.models import SupportTicket

User = get_user_model()


class HealthDashboardApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="health-it",
            password="pass12345",
            email="health@ciis.test",
            phone="03000000019",
            role="IT_SUPERADMIN",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_other_roles_cannot_open_the_board(self):
        officer = User.objects.create_user(
            username="health-guard",
            password="pass12345",
            email="guard@ciis.test",
            phone="03000000018",
            role="GUARD",
        )
        client = APIClient()
        client.force_authenticate(officer)
        response = client.get("/api/infra/health-dashboard/")
        self.assertEqual(response.status_code, 403)

    def test_board_lists_all_annex_panels(self):
        InfraDevice.objects.create(
            device_type=DeviceType.CAMERA,
            name="Gate camera",
            status=DeviceStatus.ONLINE,
            ip_address="192.168.50.20",
        )
        InfraDevice.objects.create(
            device_type=DeviceType.CAMERA,
            name="Yard camera",
            status=DeviceStatus.OFFLINE,
            ip_address="192.168.50.21",
        )
        InfraDevice.objects.create(
            device_type=DeviceType.NVR,
            name="Main NVR",
            status=DeviceStatus.ONLINE,
            ip_address="192.168.50.30",
            last_metrics={
                "channels": {"total": 4, "online": 3, "recording": 2, "offline": 1, "video_loss": 0},
                "hdd_capacity_mb": 1000,
                "hdd_free_mb": 200,
                "hdd_list": [{"id": 1, "status": "ok", "capacity_mb": 1000, "free_mb": 200}],
                "storage_ok": True,
            },
        )
        InfraDevice.objects.create(
            device_type=DeviceType.SERVER,
            name="App server",
            status=DeviceStatus.ONLINE,
            ip_address="192.168.50.40",
            last_metrics={
                "cpu_percent": 22,
                "memory_percent": 40,
                "disks": [{"mount": "C:", "percent": 55}],
                "gpus": [{"temperature_c": 61}],
            },
        )
        LaneDevice.objects.create(
            role=LaneRole.FACE_ENTRY,
            name="Facial access control",
            ip_address="192.168.50.139",
            last_test_ok=True,
        )
        SupportTicket.objects.create(
            ticket_number="HD-1",
            title="Camera down",
            requester=self.user,
            priority="P1",
            status="NEW",
        )

        response = self.client.get("/api/infra/health-dashboard/")
        self.assertEqual(response.status_code, 200, response.data)
        panels = {panel["id"]: panel for panel in response.data["panels"]}
        self.assertEqual(
            list(panels),
            ["network", "surveillance", "servers", "access", "endpoints", "telephony", "power", "building", "geofence", "service"],
        )
        self.assertEqual(panels["endpoints"]["status"], "not_connected")
        self.assertEqual(panels["telephony"]["status"], "not_connected")
        self.assertEqual(panels["building"]["status"], "not_connected")
        self.assertEqual(panels["geofence"]["status"], "not_connected")
        self.assertEqual(panels["network"]["status"], "not_connected")
        self.assertEqual(panels["surveillance"]["status"], "warning")
        cameras = next(row for row in panels["surveillance"]["metrics"] if row["label"] == "Cameras online")
        self.assertIn("1 / 2", cameras["value"])
        storage = next(row for row in panels["surveillance"]["metrics"] if row["label"] == "Storage used")
        self.assertEqual(storage["state"], "warning")
        self.assertEqual(panels["servers"]["status"], "healthy")
        self.assertEqual(panels["access"]["status"], "healthy")
        tickets = next(row for row in panels["service"]["metrics"] if row["label"] == "Open P1 / P2")
        self.assertEqual(tickets["value"], "P1 1 · P2 0")
        self.assertEqual(tickets["state"], "down")

    def test_failed_lane_device_marks_access_down(self):
        LaneDevice.objects.create(
            role=LaneRole.WALKTHROUGH,
            name="Walk-through gate",
            ip_address="192.168.50.80",
            last_test_ok=False,
        )
        response = self.client.get("/api/infra/health-dashboard/")
        panels = {panel["id"]: panel for panel in response.data["panels"]}
        self.assertEqual(panels["access"]["status"], "down")
        units = next(row for row in panels["access"]["metrics"] if row["label"] == "Units online")
        self.assertEqual(units["value"], "0 / 1 connected")
