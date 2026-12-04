"""All Cities wall: one viewer at a time, lease expires on its own, admin can take over."""

from __future__ import annotations

import shutil
import tempfile
from unittest.mock import patch

from django.core.cache import caches
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from ops_central import wall_lock
from users.models import User
from users.permissions import GLOBAL_ADMIN_ROLE

URL = "/api/ops/all-cities-wall-lock/"


class WallLockTests(TestCase):
    def setUp(self):
        self.cache_dir = tempfile.mkdtemp(prefix="wall-lock-")
        override = override_settings(
            CACHES={
                "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
                "login_guard": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "lg"},
                "wall_lock": {"BACKEND": "django.core.cache.backends.filebased.FileBasedCache", "LOCATION": self.cache_dir},
            }
        )
        override.enable()
        self.addCleanup(override.disable)
        self.addCleanup(shutil.rmtree, self.cache_dir, True)
        caches["wall_lock"].clear()
        self.officer_a = User.objects.create_user(username="col_a", password="x", email="a@example.com", role="COLLECTOR")
        self.officer_b = User.objects.create_user(username="col_b", password="x", email="b@example.com", role="COLLECTOR")
        self.admin = User.objects.create_superuser(username="root", password="x", email="r@example.com", role=GLOBAL_ADMIN_ROLE)

    def client_for(self, user) -> APIClient:
        c = APIClient()
        c.force_authenticate(user)
        return c

    def test_second_user_is_blocked_while_first_watches(self):
        a, b = self.client_for(self.officer_a), self.client_for(self.officer_b)
        res = a.post(URL)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data["held_by_me"])

        res = b.post(URL)
        self.assertEqual(res.status_code, 409)
        self.assertFalse(res.data["held_by_me"])
        self.assertEqual(res.data["holder"]["name"], "col_a")

        self.assertEqual(a.post(URL).status_code, 200)  # renewal by the holder still works

    def test_release_frees_the_wall(self):
        a, b = self.client_for(self.officer_a), self.client_for(self.officer_b)
        a.post(URL)
        self.assertFalse(a.delete(URL).data["locked"])
        self.assertEqual(b.post(URL).status_code, 200)

    def test_lease_expires_when_holder_disappears(self):
        a, b = self.client_for(self.officer_a), self.client_for(self.officer_b)
        a.post(URL)
        later = wall_lock.time.time() + wall_lock.LEASE_SEC + 1
        with patch.object(wall_lock.time, "time", return_value=later):
            self.assertEqual(b.post(URL).status_code, 200)

    def test_only_admin_can_force_take_over(self):
        a, b = self.client_for(self.officer_a), self.client_for(self.officer_b)
        a.post(URL)
        self.assertEqual(b.post(URL, {"force": True}, format="json").status_code, 409)
        res = self.client_for(self.admin).post(URL, {"force": True}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(a.post(URL).status_code, 409)  # the officer lost the wall

    def test_corrupt_cache_file_does_not_500(self):
        # A zero-filled entry (server killed mid-write) used to raise UnpicklingError forever.
        import os

        a = self.client_for(self.officer_a)
        a.post(URL)
        files = [f for f in os.listdir(self.cache_dir) if f.endswith(".djcache")]
        self.assertEqual(len(files), 1)
        with open(os.path.join(self.cache_dir, files[0]), "wb") as fh:
            fh.write(b"\x00" * 99)
        res = self.client_for(self.officer_b).post(URL)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data["held_by_me"])
