"""Single GPU face engine: refuses CPU, analyze response shape, crop retry, video-search rows.

Run: python -m unittest test_face_engine   (no GPU needed — the engine is faked)
"""
from __future__ import annotations

import sys
import types
import unittest
from unittest import mock

import numpy as np

import face_engine


class _Session:
    def __init__(self, providers):
        self._providers = providers

    def get_providers(self):
        return self._providers


class _Model:
    def __init__(self, providers):
        self.session = _Session(providers)


class _App:
    def __init__(self, first_provider):
        self.models = {
            "detection": _Model([first_provider, "CPUExecutionProvider"]),
            "recognition": _Model([first_provider, "CPUExecutionProvider"]),
        }


def _fake_ort(available):
    module = types.ModuleType("onnxruntime")
    module.get_available_providers = lambda: list(available)
    return module


class ProviderSelectionTests(unittest.TestCase):
    def test_cpu_only_onnxruntime_is_refused(self):
        with mock.patch.dict(sys.modules, {"onnxruntime": _fake_ort(["CPUExecutionProvider"])}):
            with self.assertRaises(face_engine.FaceEngineGpuError):
                face_engine.select_gpu_providers()

    def test_cpu_in_override_is_ignored(self):
        fake = _fake_ort(["DmlExecutionProvider", "CPUExecutionProvider"])
        with mock.patch.dict(sys.modules, {"onnxruntime": fake}), mock.patch.dict(
            "os.environ", {"ML_FACE_ONNX_PROVIDERS": "CPUExecutionProvider,DmlExecutionProvider"}
        ):
            self.assertEqual(face_engine.select_gpu_providers(), ["DmlExecutionProvider"])

    def test_override_with_only_cpu_is_refused(self):
        fake = _fake_ort(["DmlExecutionProvider", "CPUExecutionProvider"])
        with mock.patch.dict(sys.modules, {"onnxruntime": fake}), mock.patch.dict(
            "os.environ", {"ML_FACE_ONNX_PROVIDERS": "CPUExecutionProvider"}
        ):
            with self.assertRaises(face_engine.FaceEngineGpuError):
                face_engine.select_gpu_providers()

    def test_gpu_order_prefers_cuda(self):
        fake = _fake_ort(["CPUExecutionProvider", "DmlExecutionProvider", "CUDAExecutionProvider"])
        with mock.patch.dict(sys.modules, {"onnxruntime": fake}), mock.patch.object(
            face_engine, "_preload_cuda_libraries", lambda: None
        ), mock.patch.dict("os.environ", {"ML_FACE_ONNX_PROVIDERS": "", "CUDA_VISIBLE_DEVICES": ""}):
            self.assertEqual(face_engine.select_gpu_providers()[0], "CUDAExecutionProvider")

    def test_sub_model_that_landed_on_cpu_is_refused(self):
        face_engine.FaceEngine._verify_on_gpu(_App("DmlExecutionProvider"))  # GPU first: fine
        with self.assertRaises(face_engine.FaceEngineGpuError):
            face_engine.FaceEngine._verify_on_gpu(_App("CPUExecutionProvider"))


class _Face:
    def __init__(self, bbox, score=0.9):
        self.bbox = np.asarray(bbox, dtype=np.float32)
        self.kps = np.asarray(
            [[bbox[0] + 10, bbox[1] + 10], [bbox[2] - 10, bbox[1] + 10], [(bbox[0] + bbox[2]) / 2, bbox[1] + 25],
             [bbox[0] + 12, bbox[3] - 10], [bbox[2] - 12, bbox[3] - 10]],
            dtype=np.float32,
        )
        self.det_score = score
        self.pose = np.asarray([2.0, 5.0, 0.0], dtype=np.float32)  # pitch, yaw, roll
        vec = np.zeros(512, dtype=np.float32)
        vec[0] = 1.0
        self.normed_embedding = vec


class _FakeEngine:
    provider = "DmlExecutionProvider"
    embedding_dim = 512

    def __init__(self, faces_for_shape):
        self._faces_for_shape = faces_for_shape
        self.calls = []

    def detect(self, image, det_size=None, detect_width=None, max_num=0):
        self.calls.append(image.shape[:2])
        return list(self._faces_for_shape(image))

    def detect_crop(self, image, **_kw):
        return self.detect(image)


class AnalyzeTests(unittest.TestCase):
    def test_response_shape_and_largest_first(self):
        import face_api

        image = np.full((480, 640, 3), 120, dtype=np.uint8)
        image[100:300, 100:260] = np.random.default_rng(0).integers(0, 255, (200, 160, 3), dtype=np.uint8)
        small, big = _Face([400, 50, 440, 100]), _Face([100, 100, 260, 300])
        engine = _FakeEngine(lambda img: [small, big])
        with mock.patch.object(face_api, "get_face_engine", lambda: engine):
            out = face_api.analyze_image(image, max_faces=1)
        self.assertEqual(out["embedding_dim"], 512)
        self.assertEqual(out["image_size"], [640, 480])
        self.assertEqual(len(out["faces"]), 1)
        face = out["faces"][0]
        self.assertEqual(face["bbox"], [100.0, 100.0, 260.0, 300.0])
        self.assertEqual(len(face["embedding"]), 512)
        self.assertEqual(face["pose"], {"yaw": 5.0, "pitch": 2.0, "bucket": "front"})
        for key in ("passed", "det_score", "face_area_ratio", "blur_score", "exposure", "checks", "message"):
            self.assertIn(key, face["quality"])
        self.assertNotIn("liveness", face)
        self.assertEqual(out["variant_embeddings"], [])

    def test_dark_frame_gets_one_clahe_retry(self):
        import face_api

        dark = np.full((240, 320, 3), 10, dtype=np.uint8)
        seen = []

        def faces(img):
            seen.append(float(img.mean()))
            return [] if len(seen) <= 2 else [_Face([50, 50, 150, 170])]

        with mock.patch.object(face_api, "get_face_engine", lambda: _FakeEngine(faces)):
            out = face_api.analyze_image(dark, enhance=True)
        # nothing on the dark frame (plain + crop retry), then the CLAHE copy finds the face
        self.assertGreaterEqual(len(seen), 3)
        self.assertEqual(out["enhanced"], "clahe")
        self.assertEqual(len(out["faces"]), 1)


class CropRetryTests(unittest.TestCase):
    def test_tight_crop_is_padded_and_boxes_mapped_back(self):
        engine = face_engine.FaceEngine.__new__(face_engine.FaceEngine)
        shapes = []

        def detect(image, **_kw):
            shapes.append(image.shape[:2])
            if len(shapes) == 1:
                return []
            pad = (image.shape[0] - 112) // 2
            return [_Face([pad + 5, pad + 5, pad + 105, pad + 108])]

        engine.detect = detect
        faces = engine.detect_crop(np.zeros((112, 112, 3), dtype=np.uint8))
        self.assertEqual(len(shapes), 2)
        self.assertGreater(shapes[1][0], 112)
        self.assertEqual([round(float(v)) for v in faces[0].bbox], [5, 5, 105, 108])

    def test_large_image_is_not_retried(self):
        engine = face_engine.FaceEngine.__new__(face_engine.FaceEngine)
        calls = []
        engine.detect = lambda image, **_kw: calls.append(1) or []
        self.assertEqual(engine.detect_crop(np.zeros((1080, 1920, 3), dtype=np.uint8)), [])
        self.assertEqual(len(calls), 1)


class VideoSearchRowTests(unittest.TestCase):
    def test_face_row_layout(self):
        import video_search_face as vsf

        row = vsf._face_row(_Face([10, 20, 110, 150], score=0.77))
        self.assertEqual(row.shape, (15,))
        self.assertEqual([float(v) for v in row[:4]], [10.0, 20.0, 100.0, 130.0])
        self.assertAlmostEqual(float(row[14]), 0.77, places=5)


if __name__ == "__main__":
    unittest.main()
