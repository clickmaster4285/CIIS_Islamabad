"""Small unit checks for the recognition hardening (no DB, no models)."""


from django.test import SimpleTestCase


class MatchConfirmerTests(SimpleTestCase):
    def test_same_frame_twice_is_one_hit(self):
        from recognition.services.match_confirm import MatchConfirmer

        confirmer = MatchConfirmer()
        self.assertFalse(confirmer.observe("webcam:1", needed=2, frame_hash="a"))
        self.assertFalse(confirmer.observe("webcam:1", needed=2, frame_hash="a"))
        self.assertTrue(confirmer.observe("webcam:1", needed=2, frame_hash="b"))


class RedactTests(SimpleTestCase):
    def test_credentials_removed(self):
        from recognition.services.cctv_worker import redact

        text = redact("GET /x?width=1&rtsp_url=rtsp%3A%2F%2Fadmin%3Apw%40h failed; rtsp://admin:pw@10.0.0.1/Channels/1")
        self.assertNotIn("pw", text)
        self.assertNotIn("admin", text)


class DecodeLimitsTests(SimpleTestCase):
    def test_oversized_image_rejected_before_decode(self):
        import io

        from PIL import Image

        from recognition.services.face_engine import FaceEngine

        buf = io.BytesIO()
        Image.new("RGB", (5000, 10)).save(buf, format="PNG")
        with self.assertRaises(ValueError):
            FaceEngine.decode_image(buf.getvalue())

    def test_garbage_rejected(self):
        from recognition.services.face_engine import FaceEngine

        with self.assertRaises(ValueError):
            FaceEngine.decode_image(b"not an image")
