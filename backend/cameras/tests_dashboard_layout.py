from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

URL = "/api/cameras/dashboard-layout/"


class DashboardLayoutTests(TestCase):
    def client_for(self, name):
        user = get_user_model().objects.create_user(username=name, password="Right-pass-987", role="HR", phone=name)
        client = APIClient()
        client.force_authenticate(user)
        return client

    def test_each_user_keeps_their_own_grid(self):
        one, two = self.client_for("grid1"), self.client_for("grid2")
        self.assertEqual(one.get(URL).json(), {"saved": False, "size": 2, "slots": []})
        self.assertEqual(one.put(URL, {"size": 3, "slots": [7, None, 9]}, format="json").status_code, 200)
        self.assertEqual(one.put(URL, {"size": 4, "slots": [9, None, 7]}, format="json").status_code, 200)
        self.assertEqual(one.get(URL).json(), {"saved": True, "size": 4, "slots": [9, None, 7]})
        self.assertFalse(two.get(URL).json()["saved"])

    def test_bad_grids_are_refused(self):
        client = self.client_for("grid3")
        for bad in ({"size": 5, "slots": []}, {"size": 0, "slots": []}, {"size": 2, "slots": ["x"]}, {"size": 4, "slots": [1] * 17}):
            self.assertEqual(client.put(URL, bad, format="json").status_code, 400, bad)
        self.assertFalse(client.get(URL).json()["saved"])

    def test_login_needed(self):
        self.assertIn(APIClient().get(URL).status_code, (401, 403))
