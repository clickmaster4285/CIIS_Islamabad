from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from cameras.models import Camera, CameraStatus, Nvr, Site
from users.models import User

URL = "/api/system-info/"


class SystemInfoTests(TestCase):
    def get(self, role, **extra):
        user = User.objects.create_user(username=f"u_{role.lower()}", password="Right-pass-987", role=role, phone="0", **extra)
        client = APIClient()
        client.force_authenticate(user)
        return client.get(URL)

    def test_who_may_see_it(self):
        self.assertEqual(APIClient().get(URL).status_code, 401)
        self.assertEqual(self.get("GUARD").status_code, 403)
        self.assertEqual(self.get("COLLECTOR", allowed_modules=["System Configuration"]).status_code, 200)

    @override_settings(LOGIN_MAX_FAILURES=7)
    def test_shows_the_rules_in_force(self):
        data = self.get("ADMIN").json()
        self.assertEqual(data["security"]["password_min_length"], 8)
        self.assertEqual(data["security"]["ip_max_failures"], 7)
        admins = User.objects.filter(role__in=("ADMIN", "IT_SUPERADMIN"), is_active=True, is_deleted=False).count()
        self.assertEqual(data["security"]["overview"]["admins"], admins)
        self.assertNotIn("overview", self.get("IT_ADMIN").json()["security"])

    def test_connection_state_is_real_and_holds_no_secret(self):
        site = Site.objects.create(name="HQ", code="HQ")
        nvr = Nvr.objects.create(site=site, name="N1", ip_address="10.7.7.7", username="u", password="Secret-nvr-1")
        Camera.objects.create(nvr=nvr, channel=1, code="C1", name="Gate", status=CameraStatus.ONLINE)
        Camera.objects.create(nvr=nvr, channel=2, code="C2", name="Yard", status=CameraStatus.OFFLINE)
        res = self.get("ADMIN")
        states = {c["key"]: c["state"] for c in res.json()["connections"]}
        self.assertEqual((states["nvr"], states["lane"]), ("partial", "none"))
        self.assertNotIn("Secret-nvr-1", res.content.decode())
        self.assertNotIn("10.7.7.7", res.content.decode())
