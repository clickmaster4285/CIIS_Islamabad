from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from .models import Camera, Nvr, Site

JPEG = b"\xff\xd8picture"


class NvrViewTests(TestCase):
    def setUp(self):
        cache.clear()
        site = Site.objects.create(code="T-VIEW", name="Test")
        nvr = Nvr.objects.create(site=site, name="NVR", ip_address="192.0.2.9", username="u", password="p")
        self.camera = Camera.objects.create(nvr=nvr, name="Gate", channel=14)  # no AI server
        self.url = f"/api/cameras/{self.camera.pk}/view/"
        user = get_user_model().objects.create_user(username="u_view", password="Right-pass-987", role="ADMIN", phone="0")
        self.client = APIClient()
        self.client.force_authenticate(user)

    def test_picture_without_an_ai_server(self):
        with patch("cameras.nvr_view.requests.get", return_value=Mock(status_code=200, content=JPEG)) as get:
            res = self.client.get(self.url, {"kind": "jpeg"})
            self.client.get(self.url, {"kind": "jpeg"})
        self.assertEqual((res.status_code, res.content, res["Content-Type"]), (200, JPEG, "image/jpeg"))
        self.assertTrue(get.call_args.args[0].endswith("/channels/1401/picture"))
        self.assertEqual(get.call_count, 1)  # the second viewer got the same picture

    def test_blocked_video_port_answers_at_once(self):
        with patch("cameras.nvr_view.socket.create_connection", side_effect=TimeoutError), patch(
            "cameras.nvr_view.requests.get", return_value=Mock(status_code=401, content=b"")
        ):
            self.assertEqual(self.client.get(self.url, {"kind": "mjpeg"}).status_code, 503)
            self.assertEqual(self.client.get(self.url, {"kind": "jpeg"}).status_code, 502)

    def test_login_needed(self):
        self.assertEqual(APIClient().get(self.url).status_code, 401)
