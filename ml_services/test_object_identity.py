"""Run: python -m unittest test_object_identity  (from ml_services/)."""

import unittest
from unittest import mock

import numpy as np

import object_identity
from object_identity import ObjectIdentityRegistry


def det(class_name: str, model: str = "coco", tid: int = 1) -> dict:
    return {
        "class_name": class_name,
        "label": class_name,
        "model": model,
        "confidence": 0.9,
        "track_id": tid,
        "bbox": [10, 10, 60, 60],
    }


class PhonePassThroughTests(unittest.TestCase):
    def setUp(self):
        self.frame = np.zeros((100, 100, 3), dtype=np.uint8)
        import tempfile

        self.tmp = tempfile.mkdtemp(prefix="identity-")
        self.reg = ObjectIdentityRegistry(counter_file=f"{self.tmp}/counters.json")
        # Keep ReID model out of the test; identity objects get no embedding.
        patcher = mock.patch.object(
            object_identity, "extract_reid_embeddings", side_effect=lambda crops: [[] for _ in crops]
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_enrich(self, dets):
        return self.reg.enrich_detections("cam-1", self.frame, dets)

    def test_phones_are_kept(self):
        dets = [det("cell phone", tid=1), det("person", tid=2), det("cell phone", tid=3)]
        out = self.run_enrich(dets)
        self.assertEqual([d["class_name"] for d in out], ["cell phone", "person", "cell phone"])

    def test_phones_get_no_identity(self):
        out = self.run_enrich([det("cell phone")])
        self.assertNotIn("global_object_id", out[0])
        self.assertNotIn("reid_embedding", out[0])

    def test_person_still_gets_identity(self):
        out = self.run_enrich([det("person", tid=7)])
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].get("global_object_id"))
        self.assertTrue(out[0]["global_object_id"].startswith("GP"))


class PersistentCounterTests(unittest.TestCase):
    def test_codes_never_repeat_after_restart(self):
        import tempfile
        from pathlib import Path

        path = Path(tempfile.mkdtemp(prefix="identity-")) / "counters.json"
        first = ObjectIdentityRegistry(counter_file=path)
        self.assertEqual(first._next_code("person"), "GP1001")  # new file starts above old codes
        self.assertEqual(first._next_code("person"), "GP1002")
        self.assertEqual(first._next_code("vehicle"), "GV1001")
        restarted = ObjectIdentityRegistry(counter_file=path)
        self.assertEqual(restarted._next_code("person"), "GP1003")
        self.assertEqual(restarted._next_code("vehicle"), "GV1002")


if __name__ == "__main__":
    unittest.main()
