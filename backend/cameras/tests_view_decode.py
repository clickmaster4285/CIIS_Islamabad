"""Which GPU (or CPU) decodes the hub's viewing streams."""

import os
from unittest import mock

from django.test import SimpleTestCase

from cameras import stream_utils


class ViewDecodeDeviceTests(SimpleTestCase):
    def _pick(self, gpus, mode="auto"):
        with mock.patch.object(stream_utils, "use_nvdec", return_value=True), mock.patch.object(
            stream_utils, "_local_gpus", return_value=gpus
        ), mock.patch.dict(os.environ, {"VIEW_STREAM_DECODE": mode}):
            return stream_utils.view_decode_device()

    def test_auto_picks_gpu_with_most_free_memory(self):
        # GPU 0 nearly full (the case that starved ISB_S1_G1), GPU 1 half used
        self.assertEqual(self._pick([(0, 14_800, 16_311), (1, 8_300, 16_311)]), "1")

    def test_auto_falls_back_to_cpu_when_all_gpus_are_full(self):
        self.assertIsNone(self._pick([(0, 15_000, 16_311), (1, 14_500, 16_311)]))

    def test_fixed_device_and_cpu_modes(self):
        self.assertEqual(self._pick([(0, 15_000, 16_311)], mode="0"), "0")
        self.assertIsNone(self._pick([(0, 100, 16_311)], mode="cpu"))

    def test_cpu_decode_has_no_cuda_flags_or_hwdownload(self):
        with mock.patch.object(stream_utils, "view_decode_device", return_value=None), mock.patch.object(
            stream_utils.subprocess, "Popen"
        ) as popen, mock.patch.object(stream_utils, "ffmpeg_path", return_value="ffmpeg"):
            popen.return_value.stdout = None
            list(stream_utils.generate_view_mjpeg_frames("rtsp://x/1"))
        cmd = popen.call_args.args[0]
        self.assertNotIn("-hwaccel", cmd)
        self.assertFalse(any("hwdownload" in str(a) for a in cmd))

    def test_gpu_decode_uses_chosen_device(self):
        with mock.patch.object(stream_utils, "view_decode_device", return_value="1"), mock.patch.object(
            stream_utils, "use_nvdec", return_value=True
        ), mock.patch.object(stream_utils.subprocess, "Popen") as popen, mock.patch.object(
            stream_utils, "ffmpeg_path", return_value="ffmpeg"
        ):
            popen.return_value.stdout = None
            list(stream_utils.generate_view_mjpeg_frames("rtsp://x/1"))
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[cmd.index("-hwaccel_device") + 1], "1")
        self.assertEqual(popen.call_args.kwargs["env"]["CUDA_DEVICE_ORDER"], "PCI_BUS_ID")
