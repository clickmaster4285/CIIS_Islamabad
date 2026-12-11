"""``/media/...?w=`` serves a reduced JPEG through the same permission-checked view."""

import io
import os
import shutil
import tempfile
from unittest import mock

from django.test import RequestFactory, SimpleTestCase, override_settings
from PIL import Image

from config import media_views


def _jpeg(path: str, size=(1920, 1080)) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Image.new("RGB", size, (120, 80, 40)).save(path, "JPEG", quality=95)


class MediaThumbTests(SimpleTestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.thumbs = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, True)
        self.addCleanup(shutil.rmtree, self.thumbs, True)
        _jpeg(os.path.join(self.media, "staff", "front.jpg"))
        self.rf = RequestFactory()
        self.settings_ctx = override_settings(MEDIA_ROOT=self.media, MEDIA_THUMB_ROOT=self.thumbs)
        self.settings_ctx.enable()
        self.addCleanup(self.settings_ctx.disable)

    def _get(self, url: str, *, allowed: bool = True, user=True):
        request = self.rf.get(url)
        path = url.split("/media/", 1)[1].split("?", 1)[0]
        with mock.patch.object(media_views, "media_user_from_request", return_value=object() if user else None), mock.patch.object(
            media_views, "media_path_allowed", return_value=allowed
        ):
            return media_views.protected_media(request, path)

    def _body(self, response) -> bytes:
        if getattr(response, "streaming", False):
            return b"".join(response.streaming_content)
        return response.content

    def test_resized_copy_is_small_and_cached(self):
        res = self._get("/media/staff/front.jpg?w=160")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res["Content-Type"], "image/jpeg")
        with Image.open(io.BytesIO(self._body(res))) as im:
            self.assertEqual(im.width, 160)
        self.assertEqual(res["Cache-Control"], "private, no-store")  # same privacy header
        self.assertTrue(os.path.isfile(os.path.join(self.thumbs, "160", "staff", "front.jpg.jpg")))

    def test_widths_snap_to_fixed_sizes(self):
        req = self.rf.get("/x?w=150")
        self.assertEqual(media_views._thumb_width(req), 160)
        self.assertEqual(media_views._thumb_width(self.rf.get("/x?w=5000")), 1024)
        self.assertIsNone(media_views._thumb_width(self.rf.get("/x?w=abc")))
        self.assertIsNone(media_views._thumb_width(self.rf.get("/x?w=10")))

    def test_without_w_serves_original(self):
        res = self._get("/media/staff/front.jpg")
        with Image.open(io.BytesIO(self._body(res))) as im:
            self.assertEqual(im.size, (1920, 1080))

    def test_permission_checks_still_apply(self):
        self.assertEqual(self._get("/media/staff/front.jpg?w=160", allowed=False).status_code, 403)
        self.assertIn(self._get("/media/staff/front.jpg?w=160", user=False).status_code, (302, 401))

    def test_non_images_and_traversal_fall_back(self):
        with open(os.path.join(self.media, "staff", "doc.pdf"), "wb") as fh:
            fh.write(b"%PDF-1.4")
        self.assertIsNone(media_views._thumbnail_response("staff/doc.pdf", 160))
        self.assertIsNone(media_views._thumbnail_response("../../etc/passwd.jpg", 160))
        self.assertIsNone(media_views._thumbnail_response("staff/missing.jpg", 160))

    def test_small_source_is_served_as_is(self):
        _jpeg(os.path.join(self.media, "staff", "tiny.jpg"), size=(100, 80))
        self.assertIsNone(media_views._thumbnail_response("staff/tiny.jpg", 160))
