"""Live overlay text: enrolled staff by name, everyone else as "Unknown"."""
import unittest

from live_stream import _overlay_text, assign_overlay_ids


class OverlayUnknownTest(unittest.TestCase):
    def label(self, det):
        return _overlay_text(assign_overlay_ids([det])[0])

    def test_person_without_a_match_is_unknown(self):
        self.assertEqual(self.label({"class_name": "person", "label": "person", "global_object_id": "GP248220"}), "Unknown")

    def test_temporary_unknown_id_is_unknown(self):
        self.assertEqual(self.label({"class_name": "person", "label": "unknown:U0007", "track_id": 4}), "Unknown")

    def test_staff_keeps_the_name(self):
        text = self.label({"class_name": "person", "label": "Ali Khan", "global_object_id": "GP12"})
        self.assertIn("Ali Khan", text)

    def test_phone_label_is_untouched(self):
        det = {"class_name": "cell phone", "label": "cell phone", "track_id": 2}
        self.assertNotEqual(self.label(det), "Unknown")

    def test_detection_data_keeps_its_label(self):
        det = assign_overlay_ids([{"class_name": "person", "label": "person", "global_object_id": "GP1"}])[0]
        _overlay_text(det)
        self.assertEqual(det["label"], "person")


if __name__ == "__main__":
    unittest.main()
