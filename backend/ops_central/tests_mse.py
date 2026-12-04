"""Wall main-stream pass-through: go2rtc stream registered as bare RTSP, signed WebSocket ticket."""

from __future__ import annotations

import hashlib
import hmac
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.test import TestCase, override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from ops_central import go2rtc
from ops_central.models import RemoteServer
from users.models import User
from users.permissions import GLOBAL_ADMIN_ROLE

SECRET = "t" * 64
RTSP = "rtsp://admin:pw@10.0.0.1:554/Streaming/Channels/101"


@override_settings(GO2RTC_URL="http://127.0.0.1:1984", GO2RTC_MSE_ENABLED=True, GO2RTC_TICKET_SECRET=SECRET)
class MseTicketTests(TestCase):
    def setUp(self):
        self.server = RemoteServer.objects.create(name="Local", base_url="http://127.0.0.1:8000", is_active=True)
        self.url = f"/api/ops/servers/{self.server.pk}/mse/?stream_key=cam-1"
        admin = User.objects.create_superuser(username="root", password="x", email="r@example.com", role=GLOBAL_ADMIN_ROLE)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=admin).key}")

    def test_returns_signed_ws_path_for_main_stream(self):
        with patch("ops_central.views._resolve_stream_rtsp_url", return_value=RTSP), patch(
            "ops_central.views._go2rtc_ensure_passthrough", return_value=True
        ) as ensure:
            res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200, res.data)
        name = f"s{self.server.pk}_cam-1_main"
        ensure.assert_called_once_with(name, RTSP)
        u = urlparse(res.data["ws_path"])
        self.assertEqual(u.path, "/go2rtc/api/ws")
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.assertEqual(q["src"], name)
        self.assertGreater(int(q["exp"]), time.time())
        want = hmac.new(SECRET.encode(), f"{name}.{q['exp']}".encode(), hashlib.sha256).hexdigest()
        self.assertEqual(q["sig"], want)
        self.assertNotIn("pw", res.data["ws_path"])  # NVR password never reaches the browser

    def test_requires_login(self):
        self.assertEqual(APIClient().get(self.url).status_code, 401)

    @override_settings(GO2RTC_TICKET_SECRET="")
    def test_off_without_secret(self):
        self.assertEqual(self.client.get(self.url).status_code, 503)


@override_settings(GO2RTC_URL="http://127.0.0.1:1984")
class PassthroughStreamTests(TestCase):
    def test_registers_bare_rtsp_not_ffmpeg(self):
        with patch.object(go2rtc, "_list_streams", return_value={}), patch.object(
            go2rtc, "_put_stream", return_value=True
        ) as put:
            self.assertTrue(go2rtc.ensure_passthrough_stream("s2_cam-1_main", RTSP))
        put.assert_called_once_with("s2_cam-1_main", RTSP, timeout=5.0)

    def test_reuses_existing_passthrough(self):
        existing = {"s2_cam-1_main": {"producers": [{"url": RTSP}]}}
        with patch.object(go2rtc, "_list_streams", return_value=existing), patch.object(go2rtc, "_put_stream") as put:
            self.assertTrue(go2rtc.ensure_passthrough_stream("s2_cam-1_main", RTSP))
        put.assert_not_called()

    def test_replaces_transcoding_source(self):
        existing = {"s2_cam-1_main": {"producers": [{"url": f"ffmpeg:{RTSP}#video=h264"}]}}
        with patch.object(go2rtc, "_list_streams", return_value=existing), patch.object(
            go2rtc, "_put_stream", return_value=True
        ) as put:
            self.assertTrue(go2rtc.ensure_passthrough_stream("s2_cam-1_main", RTSP))
        put.assert_called_once()


class WebRtcOfferTests(TestCase):
    @override_settings(GO2RTC_URL="http://127.0.0.1:1984")
    def test_stripped_offer_gets_its_final_crlf_back(self):
        """go2rtc answers a stripped SDP (no final CRLF) with HTTP 500 "EOF"."""
        captured = {}

        def fake_post(url, data=None, **kw):
            captured["data"] = data

            class R:
                status_code = 201
                text = "v=0\r\n"

            return R()

        with patch.object(go2rtc.requests, "post", side_effect=fake_post):
            answer, _ = go2rtc.exchange_webrtc_sdp("s2_cam-1", "v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\ns=-")
        self.assertTrue(answer)
        self.assertEqual(captured["data"], b"v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\ns=-\r\n")
