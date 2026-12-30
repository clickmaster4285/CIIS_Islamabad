from unittest import mock

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from city_sync.models import HqReferenceItem
from users import list_options
from users.models import ListOption, Staff, User

MANAGE = "/api/lists/manage/"
PW = "Right-pass-987"


def client_for(role, **extra):
    user = User.objects.create_user(username=f"u_{role.lower()}", password=PW, role=role, phone="0", **extra)
    client = APIClient()
    client.force_authenticate(user)
    return client


class ListOptionTests(TestCase):
    def setUp(self):
        self.admin = client_for("ADMIN")

    def add(self, kind, label, **extra):
        return self.admin.post(MANAGE, {"kind": kind, "label": label, **extra}, format="json")

    def change(self, pk, **data):
        return self.admin.patch(f"{MANAGE}{pk}/", data, format="json")

    def new_user(self, client=None, **data):
        body = {"username": "zara", "password": PW, "email": "z@example.com", "full_name": "Zara", "phone": "0", "role": "GUARD"}
        return (client or self.admin).post("/api/users/", {**body, **data}, format="json")

    def test_starts_with_the_old_lists(self):
        data = self.admin.get("/api/lists/").json()
        self.assertEqual(len(data["role"]), len(User.ROLE_CHOICES))
        self.assertEqual({o["value"] for o in data["location"]}, {c for c, _l in User.LOCATION_CHOICES})
        self.assertEqual(len(data["bps"]), 22)
        self.assertIn("ASD, Islamabad", {o["value"] for o in data["transfer_from"]})

    def test_only_the_super_admin_changes_lists(self):
        for role in ("LOCATION_ADMIN", "HR", "IT_SUPERADMIN"):
            client = client_for(role, allowed_modules=["System Configuration"])
            self.assertEqual(client.get("/api/lists/").status_code, 200)
            self.assertEqual(client.get(MANAGE).status_code, 403)
            self.assertEqual(client.post(MANAGE, {"kind": "bps", "label": "BPS-23"}, format="json").status_code, 403)
        self.assertEqual(APIClient().get("/api/lists/").status_code, 401)

    def test_new_role_and_location_can_be_given_to_a_user(self):
        self.assertEqual(self.new_user(role="TAX_OFFICER").status_code, 400)
        self.assertEqual(self.add("role", "Tax Officer", modules=["Armory", "nonsense"]).status_code, 201)
        self.assertEqual(self.add("location", "Swat").json()["value"], "SWAT")
        res = self.new_user(role="TAX_OFFICER", location="SWAT")
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()["allowed_modules"], ["Armory"])
        found = self.admin.get("/api/users/?role=TAX_OFFICER&location=SWAT").json()
        self.assertEqual(len(found["results"] if isinstance(found, dict) else found), 1)

    def test_hr_cannot_hand_out_a_new_role(self):
        self.add("role", "Tax Officer", modules=["Armory"])
        res = self.new_user(client_for("HR", location="ISLAMABAD"), role="TAX_OFFICER")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(User.objects.filter(username="zara").exists())

    def test_role_modules_follow_except_for_a_personal_choice(self):
        role = self.add("role", "Tax Officer", modules=["Armory"]).json()
        a = self.new_user(role="TAX_OFFICER").json()["id"]
        b = self.new_user(role="TAX_OFFICER", username="own", allowed_modules=["Seizure Management"]).json()["id"]
        self.assertEqual(self.change(role["id"], modules=["Human Resource"]).status_code, 200)
        self.assertEqual(User.objects.get(pk=a).allowed_modules, ["Human Resource"])
        self.assertEqual(User.objects.get(pk=b).allowed_modules, ["Seizure Management"])
        guard = ListOption.objects.get(kind="role", value="GUARD")
        self.assertEqual(self.change(guard.pk, modules=["Armory"]).status_code, 400)

    def test_switched_off_is_not_offered_but_old_records_keep_it(self):
        self.add("location", "Kohat")
        user = User.objects.create_user(username="old", password=PW, role="GUARD", phone="0", location="KOHAT")
        self.change(ListOption.objects.get(kind="location", value="KOHAT").pk, is_active=False)
        self.assertEqual(self.new_user(location="KOHAT").status_code, 400)
        res = self.admin.patch(f"/api/users/{user.pk}/", {"location": "KOHAT", "full_name": "Old"}, format="json")
        self.assertEqual(res.status_code, 200)

    def test_protected_entries(self):
        admin_role = ListOption.objects.get(kind="role", value="ADMIN")
        self.assertEqual(self.change(admin_role.pk, is_active=False).status_code, 400)
        self.assertEqual(self.admin.delete(f"{MANAGE}{admin_role.pk}/").status_code, 400)
        own = self.add("location", "Swat").json()
        User.objects.create_user(username="s", password=PW, role="GUARD", phone="0", location="SWAT")
        self.assertEqual(self.admin.delete(f"{MANAGE}{own['id']}/").status_code, 400)
        free = self.add("bps", "BPS-23").json()
        self.assertEqual(free["value"], "23")
        self.assertEqual(self.admin.delete(f"{MANAGE}{free['id']}/").status_code, 204)

    def test_bad_input(self):
        for body in (
            {"kind": "role", "label": "guard"},  # same name
            {"kind": "role", "label": "Gate guard", "code": "GUARD"},  # same code
            {"kind": "location", "label": "A location with a very long name"},
            {"kind": "location", "label": "123"},
            {"kind": "bps", "label": ""},
            {"kind": "nothing", "label": "abc"},
        ):
            self.assertEqual(self.admin.post(MANAGE, body, format="json").status_code, 400, body)

    def test_renaming_a_transfer_office_corrects_the_employees(self):
        staff = Staff.objects.create(full_name="A", transferred_from="QRF, Islamabad", transferred_to="QRF, Islamabad")
        row = ListOption.objects.get(kind="transfer_from", value="QRF, Islamabad")
        self.assertEqual(self.change(row.pk, label="QRF Islamabad City").json()["value"], "QRF Islamabad City")
        staff.refresh_from_db()
        self.assertEqual((staff.transferred_from, staff.transferred_to), ("QRF Islamabad City", "QRF, Islamabad"))


class HeadOfficeToCityTests(TestCase):
    def test_published_by_head_office_and_applied_by_city(self):
        with mock.patch("city_sync.identity.is_hq", return_value=True), mock.patch(
            "city_sync.reference_sync.is_hq", return_value=True
        ), self.captureOnCommitCallbacks(execute=True):
            list_options.add("location", "Thakot")
            list_options.add("location", "Swat")
        payload = HqReferenceItem.objects.get(entity_type="list_options", entity_key="location").payload
        ListOption.objects.filter(kind="location", value="SWAT").delete()
        payload["options"] = [o for o in payload["options"] if o["value"] != "THAKOT"]

        list_options.apply_from_head_office("location", payload)
        self.assertIn("SWAT", list_options.labels("location"))
        self.assertNotIn("THAKOT", list_options.labels("location"))
        list_options.apply_from_head_office("location", {})  # an empty message must not wipe the list
        self.assertIn("SWAT", list_options.labels("location"))

    @override_settings(SYSTEM_ROLE="city")
    def test_city_cannot_change_lists(self):
        admin = client_for("ADMIN")
        self.assertFalse(admin.get(MANAGE).json()["editable"])
        self.assertEqual(admin.post(MANAGE, {"kind": "bps", "label": "BPS-23"}, format="json").status_code, 400)
