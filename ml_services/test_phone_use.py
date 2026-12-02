"""Run: python -m unittest test_phone_use  (from ml_services/)."""

import unittest

from phone_use import PhoneUseHold, mark_phone_users, phone_person_score


def person(bbox, tid=None, keypoints=None):
    d = {"class_name": "person", "class_id": 0, "label": "person", "confidence": 0.9, "bbox": list(bbox)}
    if tid is not None:
        d["track_id"] = tid
    if keypoints is not None:
        d["keypoints"] = keypoints
    return d


def phone(bbox, conf=0.7):
    return {"class_name": "cell phone", "class_id": 67, "label": "cell phone", "confidence": conf, "bbox": list(bbox)}


def kps(**points):
    """17 COCO keypoints, all hidden except the named ones (x, y)."""
    names = {"nose": 0, "left_ear": 3, "right_ear": 4, "left_wrist": 9, "right_wrist": 10}
    out = [[0.0, 0.0, 0.0] for _ in range(17)]
    for name, (x, y) in points.items():
        out[names[name]] = [float(x), float(y), 0.9]
    return out


class BoxOnlyTests(unittest.TestCase):
    """No pose keypoints: phone must sit in the upper part of the person box."""

    def test_phone_in_hands_marks_person(self):
        p = person([100, 100, 200, 400])
        ph = phone([140, 220, 160, 250])
        mark_phone_users([p, ph])
        self.assertTrue(p["using_phone"])
        self.assertEqual(p["phone_conf"], 0.7)
        self.assertEqual(p["phone_bbox"], [140, 220, 160, 250])
        self.assertTrue(ph["held"])

    def test_phone_at_feet_is_not_use(self):
        p = person([100, 100, 200, 400])
        ph = phone([140, 370, 160, 395])  # bottom 30% of the box
        mark_phone_users([p, ph])
        self.assertNotIn("using_phone", p)
        self.assertNotIn("held", ph)

    def test_phone_outside_person_is_not_use(self):
        p = person([100, 100, 200, 400])
        ph = phone([300, 200, 320, 230])
        mark_phone_users([p, ph])
        self.assertNotIn("using_phone", p)

    def test_phone_goes_to_nearest_person_when_boxes_overlap(self):
        a = person([100, 100, 220, 400])
        b = person([180, 100, 300, 400])
        ph = phone([250, 200, 270, 230])  # inside both, nearer b's centre
        mark_phone_users([a, b, ph])
        self.assertNotIn("using_phone", a)
        self.assertTrue(b["using_phone"])

    def test_stale_flags_are_cleared(self):
        p = person([100, 100, 200, 400])
        p.update(using_phone=True, phone_conf=0.5, phone_bbox=[1, 1, 2, 2])
        mark_phone_users([p])
        self.assertNotIn("using_phone", p)
        self.assertNotIn("phone_bbox", p)


class KeypointTests(unittest.TestCase):
    """With pose: phone must be near a wrist or the face, wherever it is in the box."""

    def test_phone_at_wrist(self):
        p = person([100, 100, 200, 400], keypoints=kps(right_wrist=(150, 260)))
        ph = phone([145, 255, 160, 275])
        mark_phone_users([p, ph])
        self.assertTrue(p["using_phone"])

    def test_phone_at_ear_is_a_call(self):
        p = person([100, 100, 200, 400], keypoints=kps(left_ear=(170, 130), left_wrist=(190, 300)))
        ph = phone([165, 120, 180, 145])
        mark_phone_users([p, ph])
        self.assertTrue(p["using_phone"])

    def test_phone_in_box_but_far_from_hands_and_face(self):
        # In the upper box (box-only rule would accept it), but pose says hands are elsewhere.
        p = person([100, 100, 200, 400], keypoints=kps(nose=(150, 120), left_wrist=(110, 330), right_wrist=(190, 330)))
        ph = phone([145, 200, 160, 220])
        self.assertIsNone(phone_person_score(ph, p))
        mark_phone_users([p, ph])
        self.assertNotIn("using_phone", p)

    def test_best_phone_confidence_wins(self):
        p = person([100, 100, 200, 400], keypoints=kps(left_wrist=(120, 260), right_wrist=(180, 260)))
        mark_phone_users([p, phone([115, 255, 128, 270], conf=0.4), phone([175, 255, 188, 270], conf=0.8)])
        self.assertEqual(p["phone_conf"], 0.8)


class HoldTests(unittest.TestCase):
    def test_flag_held_on_track_for_a_few_seconds(self):
        hold = PhoneUseHold(hold_sec=3.0)
        seen = person([0, 0, 10, 30], tid=5)
        seen.update(using_phone=True, phone_conf=0.6, phone_bbox=[1, 1, 2, 2])
        hold.apply("cam", [seen], now=100.0)
        missed = person([0, 0, 10, 30], tid=5)
        hold.apply("cam", [missed], now=102.0)
        self.assertTrue(missed["using_phone"])
        self.assertTrue(missed["phone_held_over"])
        later = person([0, 0, 10, 30], tid=5)
        hold.apply("cam", [later], now=104.0)
        self.assertNotIn("using_phone", later)

    def test_hold_is_per_camera_and_track(self):
        hold = PhoneUseHold(hold_sec=3.0)
        seen = person([0, 0, 10, 30], tid=5)
        seen["using_phone"] = True
        hold.apply("cam-a", [seen], now=100.0)
        other_cam = person([0, 0, 10, 30], tid=5)
        other_track = person([0, 0, 10, 30], tid=6)
        hold.apply("cam-b", [other_cam], now=101.0)
        hold.apply("cam-a", [other_track], now=101.0)
        self.assertNotIn("using_phone", other_cam)
        self.assertNotIn("using_phone", other_track)
        hold.clear_camera("cam-a")
        again = person([0, 0, 10, 30], tid=5)
        hold.apply("cam-a", [again], now=101.0)
        self.assertNotIn("using_phone", again)


if __name__ == "__main__":
    unittest.main()
