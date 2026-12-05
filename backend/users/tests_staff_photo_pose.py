"""Staff photo upload paths keep the guided-capture pose (and never crash on the pose lookup)."""

import re

from django.test import SimpleTestCase

from recognition.services.pose import STAFF_PHOTO_POSES
from users.staff_photos import _unique_staff_path, photo_pose


class StaffPhotoPoseTests(SimpleTestCase):
    def test_pose_ids_match_frontend(self):
        src = open("../frontend/src/lib/face-poses.ts", encoding="utf-8").read()
        frontend_ids = set(re.findall(r'\{\s*id:\s*"([a-z_]+)"', src))
        self.assertEqual(frontend_ids, set(STAFF_PHOTO_POSES))

    def test_guided_capture_keeps_pose_in_path(self):
        path = _unique_staff_path("pose-left_slight.jpg")
        self.assertRegex(path, r"^staff/[0-9a-f]{32}__left_slight\.jpg$")
        self.assertEqual(photo_pose(path), "left_slight")

    def test_plain_upload_has_no_pose(self):
        path = _unique_staff_path("IMG_1234.PNG")
        self.assertRegex(path, r"^staff/[0-9a-f]{32}\.png$")
        self.assertEqual(photo_pose(path), "")

    def test_unknown_pose_is_ignored(self):
        self.assertNotIn("__", _unique_staff_path("pose-sideways.jpg"))
