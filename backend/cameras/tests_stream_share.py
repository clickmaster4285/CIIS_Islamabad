"""Viewing streams: one shared decoder per camera, NVR sub-stream URLs."""

import sys
import threading
import time
from unittest import mock

from django.test import SimpleTestCase

from cameras import stream_utils as su

# Stand-in for ffmpeg: writes a tiny "JPEG" (SOI ... EOI) every 50 ms until killed.
FAKE_FFMPEG = [
    sys.executable,
    "-c",
    "import sys,time\n"
    "i=0\n"
    "while True:\n"
    "    sys.stdout.buffer.write(b'\\xff\\xd8frame%d\\xff\\xd9' % i); sys.stdout.buffer.flush(); i+=1; time.sleep(0.05)\n",
]


def _take(gen, n):
    out = []
    for part in gen:
        out.append(part)
        if len(out) >= n:
            break
    return out


class SubStreamUrlTests(SimpleTestCase):
    def test_hikvision_main_to_sub(self):
        self.assertEqual(
            su.sub_stream_url("rtsp://u:p@10.0.0.1:554/Streaming/Channels/101"),
            "rtsp://u:p@10.0.0.1:554/Streaming/Channels/102",
        )
        self.assertEqual(
            su.sub_stream_url("rtsp://u:p@10.0.0.1:554/Streaming/Channels/2301?transportmode=unicast"),
            "rtsp://u:p@10.0.0.1:554/Streaming/Channels/2302?transportmode=unicast",
        )

    def test_dahua_main_to_sub(self):
        self.assertEqual(
            su.sub_stream_url("rtsp://u:p@10.0.0.2/cam/realmonitor?channel=4&subtype=0"),
            "rtsp://u:p@10.0.0.2/cam/realmonitor?channel=4&subtype=1",
        )

    def test_unknown_format_has_no_sub(self):
        self.assertEqual(su.sub_stream_url("rtsp://10.0.0.3/live/main"), "")
        self.assertEqual(su.sub_stream_url(""), "")


class SharedDecoderTests(SimpleTestCase):
    def setUp(self):
        self.starts = 0
        p = mock.patch.object(su, "_linger_sec", return_value=0.5)
        p.start()
        self.addCleanup(p.stop)

    def _build(self):
        self.starts += 1
        return list(FAKE_FFMPEG), None

    def tearDown(self):
        for share in list(su._shared.values()):
            share.stop()

    def test_viewers_share_one_process_and_it_stops_after_the_last_leaves(self):
        a = su._shared_frames("cam-1", self._build)
        b = su._shared_frames("cam-1", self._build)
        got_a = _take(a, 3)
        got_b = _take(b, 3)
        self.assertEqual(self.starts, 1)
        self.assertTrue(all(part.startswith(b"--frame") for part in got_a + got_b))
        self.assertEqual(su.shared_stream_count(), 1)
        self.assertIsNotNone(su.shared_latest_frame("cam-1"))  # snapshot needs no new ffmpeg
        a.close()
        b.close()
        deadline = time.monotonic() + 5
        while su.shared_stream_count() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(su.shared_stream_count(), 0)

    def test_different_cameras_get_their_own_process(self):
        a = su._shared_frames("cam-1", self._build)
        b = su._shared_frames("cam-2", self._build)
        _take(a, 1)
        _take(b, 1)
        self.assertEqual(self.starts, 2)
        a.close()
        b.close()

    def test_viewer_ends_when_the_decoder_dies(self):
        gen = su._shared_frames("cam-3", self._build)
        _take(gen, 1)
        su._shared["cam-3"].stop()
        done = threading.Event()

        def drain():
            for _ in gen:
                pass
            done.set()

        threading.Thread(target=drain, daemon=True).start()
        self.assertTrue(done.wait(5))
