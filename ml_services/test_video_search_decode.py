"""Run: python -m unittest test_video_search_decode  (from ml_services/).

Find-in-Video frame sampling (one continuous ffmpeg decode instead of a seek per sample) and the
score-based verification rule.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest import mock

import cv2
import numpy as np

import video_search as vs

# One solid colour per second, so a frame's colour tells which second it came from.
COLOURS = [(0, 0, 255), (0, 255, 0), (255, 0, 0), (0, 255, 255), (255, 0, 255), (255, 255, 0)]


def _make_video(path: str, fps: int = 10) -> None:
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (320, 240))
    for colour in COLOURS:
        frame = np.zeros((240, 320, 3), dtype=np.uint8)
        frame[:] = colour
        for _ in range(fps):
            writer.write(frame)
    writer.release()


def _nearest_colour(frame: np.ndarray) -> int:
    mean = frame.reshape(-1, 3).mean(axis=0)
    return int(np.argmin([np.abs(mean - np.array(c)).sum() for c in COLOURS]))


class FrameSamplingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.video = os.path.join(cls.dir, "colours.mp4")
        _make_video(cls.video)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def _frames(self, **kw):
        cap = cv2.VideoCapture(self.video)
        try:
            return list(vs._iter_frames(self.video, cap, fps=10.0, duration=6.0, sample_fps=1.0, **kw))
        finally:
            cap.release()

    def test_ffmpeg_decode_times_match_content(self):
        if vs._probe_size(self.video) is None:
            self.skipTest("ffprobe not available")
        frames = self._frames()
        self.assertEqual([round(t, 2) for t, _ in frames], [0.0, 1.0, 2.0, 3.0, 4.0, 5.0])
        for t, frame in frames:
            self.assertEqual(_nearest_colour(frame), int(t), f"frame at {t}s shows the wrong second")
            self.assertTrue(frame.flags.writeable)

    def test_falls_back_to_seeking_without_ffmpeg(self):
        with mock.patch.object(vs, "_ffmpeg_decode_enabled", return_value=False):
            frames = self._frames()
        self.assertEqual(len(frames), 6)
        self.assertEqual(_nearest_colour(frames[3][1]), 3)

    def test_falls_back_when_ffmpeg_yields_nothing(self):
        with mock.patch.object(vs, "_iter_ffmpeg_frames", return_value=iter(())):
            frames = self._frames()
        self.assertEqual(len(frames), 6)


class StrictThresholdTests(unittest.TestCase):
    def check(self, match_type, score, *, is_person=True):
        hit = {"match_type": match_type, "score": score}
        return vs._passes_strict_thresholds(hit, is_person=is_person, face_threshold=0.45, reid_threshold=0.88)

    def test_face_needs_margin(self):
        self.assertFalse(self.check("face", 0.46))
        self.assertTrue(self.check("face", 0.47))
        self.assertTrue(self.check("face+appearance", 0.75))

    def test_appearance(self):
        self.assertTrue(self.check("appearance", 0.88))
        self.assertFalse(self.check("appearance", 0.88, is_person=False))
        self.assertTrue(self.check("appearance", 0.90, is_person=False))


class WorkerProcessTests(unittest.TestCase):
    """Search jobs on DirectML run in a worker process; progress is relayed through a file."""

    def setUp(self):
        import video_search_jobs as vsj

        self.vsj = vsj
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.image = os.path.join(self.dir, "query.jpg")
        open(self.image, "wb").write(b"jpeg")

    def test_env_switch(self):
        for raw, expected in (("true", True), ("0", False), ("off", False), ("yes", True)):
            with mock.patch.dict(os.environ, {"ML_VIDEO_SEARCH_PROCESS": raw}):
                self.assertIs(self.vsj.use_worker_process(), expected)
        with mock.patch.dict(os.environ, {"ML_VIDEO_SEARCH_PROCESS": "auto"}), mock.patch.object(self.vsj.sys, "platform", "linux"):
            self.assertFalse(self.vsj.use_worker_process())

    def test_progress_and_result_come_back(self):
        from concurrent.futures import ThreadPoolExecutor
        import time as _t

        def fake_worker(image_path, video_path, kwargs, progress_path):
            for pct in (10, 50):
                self.vsj._write_progress(progress_path, pct, f"at {pct}")
                _t.sleep(1.2)
            return {"segments": [], "kwargs": kwargs}

        seen = []
        with mock.patch.object(self.vsj, "use_worker_process", return_value=True), \
                mock.patch.object(self.vsj, "_worker_pool", return_value=ThreadPoolExecutor(1)), \
                mock.patch.object(self.vsj, "_search_in_worker", fake_worker):
            out = self.vsj._search("job1", self.image, "v.mp4", {"clip_seconds": 4}, lambda p, m: seen.append((p, m)))
        self.assertEqual(out["kwargs"], {"clip_seconds": 4})
        self.assertIn((10, "at 10"), seen)
        self.assertIn((50, "at 50"), seen)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "progress_job1.json")))

    def test_crashed_worker_is_reported_and_replaced(self):
        from concurrent.futures import Future
        from concurrent.futures.process import BrokenProcessPool

        broken = Future()
        broken.set_exception(BrokenProcessPool("worker died"))
        pool = mock.Mock()
        pool.submit.return_value = broken
        with mock.patch.object(self.vsj, "use_worker_process", return_value=True), \
                mock.patch.object(self.vsj, "_worker_pool", return_value=pool), \
                mock.patch.object(self.vsj, "_drop_worker_pool") as drop:
            with self.assertRaisesRegex(RuntimeError, "stopped unexpectedly"):
                self.vsj._search("job2", self.image, "v.mp4", {}, lambda p, m: None)
        drop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
