"""ScreenGuard phone detector: streak hysteresis, mouse veto, live pipeline wiring, real model."""

import os
import unittest
from unittest import mock

import numpy as np

import phone_detector as pd


def _phone(conf=0.6, box=(100, 100, 140, 180)):
    return pd._phone_det(box, conf)


class StreakTests(unittest.TestCase):
    def test_needs_two_frames_in_a_row_then_holds_for_three_clear_frames(self):
        st = pd.PhoneAlertState(streak_on=2, streak_off=3)
        self.assertEqual(st.apply("cam", [_phone()]), [])  # 1st hit: not confirmed yet
        self.assertEqual(len(st.apply("cam", [_phone()])), 1)  # 2nd in a row: reported
        self.assertTrue(st.active("cam"))
        held = st.apply("cam", [])  # clear frame 1: last box re-sent as stale
        self.assertEqual(len(held), 1)
        self.assertTrue(held[0]["stale"])
        self.assertTrue(st.apply("cam", [])[0]["stale"])  # clear frame 2
        self.assertEqual(st.apply("cam", []), [])  # clear frame 3: alert off
        self.assertFalse(st.active("cam"))

    def test_single_flicker_never_reports(self):
        st = pd.PhoneAlertState(streak_on=2, streak_off=3)
        for _ in range(5):
            self.assertEqual(st.apply("cam", [_phone()]), [])
            self.assertEqual(st.apply("cam", []), [])

    def test_cameras_are_independent(self):
        st = pd.PhoneAlertState(streak_on=2, streak_off=3)
        st.apply("a", [_phone()])
        self.assertEqual(st.apply("b", [_phone()]), [])
        self.assertEqual(len(st.apply("a", [_phone()])), 1)
        st.clear_camera("a")
        self.assertFalse(st.active("a"))


class _FakeDetector(pd.PhoneDetector):
    """PhoneDetector with a scripted model: no onnxruntime session."""

    def __init__(self, stage1, crop):
        self.settings = pd.load_settings()
        self._stage1, self._crop = stage1, crop

    def _batch(self, frames, imgsz, classes, conf, auto_rect=False):
        if auto_rect:
            return [self._stage1]
        return [self._crop for _ in frames]


def _b(*xyxy):
    return np.array(xyxy, dtype=np.float32)


class MouseVetoTests(unittest.TestCase):
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)

    def test_phone_kept(self):
        det = _FakeDetector([(_b(100, 100, 140, 180), 0.7, pd.PHONE_CLASS_ID)], [])
        phones, vetoed = det.detect(self.frame)
        self.assertEqual(len(phones), 1)
        self.assertEqual(phones[0]["class_name"], "cell phone")
        self.assertEqual(phones[0]["model"], "phone")
        self.assertEqual(vetoed, [])

    def test_full_frame_mouse_vetoes_phone(self):
        det = _FakeDetector(
            [(_b(100, 100, 140, 180), 0.4, pd.PHONE_CLASS_ID), (_b(102, 102, 140, 178), 0.8, pd.MOUSE_CLASS_ID)], []
        )
        phones, vetoed = det.detect(self.frame)
        self.assertEqual(phones, [])
        self.assertEqual(vetoed[0]["reason"], "mouse")

    def test_zoomed_crop_mouse_vetoes_phone(self):
        # Crop origin for this box: side 256 around centre (120, 140) -> (0, 12)
        det = _FakeDetector(
            [(_b(100, 100, 140, 180), 0.5, pd.PHONE_CLASS_ID)],
            [(_b(100, 88, 140, 168), 0.9, pd.MOUSE_CLASS_ID)],
        )
        phones, vetoed = det.detect(self.frame)
        self.assertEqual(phones, [])
        self.assertEqual(len(vetoed), 1)

    def test_low_confidence_phone_dropped(self):
        det = _FakeDetector([(_b(100, 100, 140, 180), 0.1, pd.PHONE_CLASS_ID)], [])
        self.assertEqual(det.detect(self.frame)[0], [])


class LivePipelineTests(unittest.TestCase):
    def test_phones_only_on_phone_detection_cameras(self):
        from live_stream import filter_detections_for_purposes

        dets = [_phone(), {"class_name": "person", "label": "person", "confidence": 0.9, "bbox": [0, 0, 9, 9]}]
        self.assertEqual(len(filter_detections_for_purposes([dict(d) for d in dets], ["phone_detection"])), 2)
        kept = filter_detections_for_purposes([dict(d) for d in dets], ["face_recognition"])
        self.assertEqual([d["class_name"] for d in kept], ["person"])


@unittest.skipUnless(pd.DEFAULT_ONNX.is_file() or os.getenv("ML_PHONE_ONNX"), "phone ONNX model not installed")
class RealModelTests(unittest.TestCase):
    def test_model_loads_and_runs(self):
        det = pd.PhoneDetector()
        phones, vetoed = det.detect(np.full((1440, 2560, 3), 127, dtype=np.uint8))
        self.assertEqual(phones, [])  # blank grey frame: nothing
        self.assertIsInstance(vetoed, list)
        tensor = np.zeros((2, 3, 320, 320), dtype=np.float32)  # batched crop size works
        self.assertEqual(det._run(tensor).shape[:2], (2, 84))


if __name__ == "__main__":
    unittest.main()
