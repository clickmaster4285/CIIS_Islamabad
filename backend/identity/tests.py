"""Identity engine and the human review loop (synthetic embeddings — no face model)."""

from unittest.mock import patch

import numpy as np
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from identity.models import (
    DecisionOutcome,
    FaceGalleryEntry,
    GallerySource,
    IdentityDecision,
    IdentityProfile,
    ReviewStatus,
)
from identity.services import attendance_policy
from identity.services.engine import PersonIdentityEngine
from identity.services.gallery import INSIGHTFACE_MODEL, add_live_entry, get_gallery_index
from identity.services.quality import FaceQuality
from users.models import Attendance, Staff, User

RNG = np.random.default_rng(7)
DIM = 512


def unit(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def near(base, sim):
    """A unit vector with cosine similarity ≈ ``sim`` to ``base``."""
    noise = unit(RNG.normal(size=DIM))
    noise = unit(noise - (noise @ base) * base)
    return unit(sim * base + np.sqrt(1 - sim**2) * noise)


def good_quality(score=0.8):
    return FaceQuality(score=score, det_score=0.9, face_px=120, blur=200, yaw=5, pitch=3, brightness=120)


@override_settings(
    ATTENDANCE_CCTV_SIMILARITY_THRESHOLD=0.38,
    IDENTITY_MIN_MARGIN=0.05,
    IDENTITY_ACCEPT_CONFIDENCE=0.55,
    IDENTITY_UNKNOWN_RECORD_INTERVAL_SEC=0,
    IDENTITY_REVIEW_RECORD_INTERVAL_SEC=0,
)
class IdentityEngineTests(TestCase):
    def setUp(self):
        self.ahmed = Staff.objects.create(full_name="Ahmed", cnic="11111-1111111-1")
        self.ali = Staff.objects.create(full_name="Ali", cnic="22222-2222222-2")
        self.ahmed_face = unit(RNG.normal(size=DIM))
        self.ali_face = unit(RNG.normal(size=DIM))
        for staff, face in ((self.ahmed, self.ahmed_face), (self.ali, self.ali_face)):
            for _ in range(3):
                FaceGalleryEntry.objects.create(
                    staff=staff,
                    model_name=INSIGHTFACE_MODEL,
                    embedding=near(face, 0.85).tolist(),
                    source=GallerySource.ENROLLMENT,
                    quality_score=0.8,
                )
        get_gallery_index().refresh(force=True)
        self.engine = PersonIdentityEngine()

    def test_strong_match_is_accepted_and_explained(self):
        r = self.engine.identify(near(self.ahmed_face, 0.7), quality=good_quality(), source="cctv")
        self.assertEqual(r.outcome, DecisionOutcome.ACCEPTED)
        self.assertEqual(r.staff_id, self.ahmed.pk)
        self.assertGreater(r.factors["margin"], 0.2)
        self.assertIn("margin", r.reason)

    def test_borderline_similarity_goes_to_review(self):
        r = self.engine.identify(near(self.ahmed_face, 0.40), quality=good_quality(), source="cctv")
        self.assertEqual(r.outcome, DecisionOutcome.REVIEW)
        self.assertEqual(r.staff_id, self.ahmed.pk)

    def test_blurry_face_is_not_auto_accepted(self):
        r = self.engine.identify(near(self.ahmed_face, 0.6), quality=good_quality(0.1), source="cctv")
        self.assertEqual(r.outcome, DecisionOutcome.REVIEW)
        self.assertIn("quality", r.reason)

    def test_stranger_is_unknown(self):
        r = self.engine.identify(unit(RNG.normal(size=DIM)), quality=good_quality(), source="cctv")
        self.assertEqual(r.outcome, DecisionOutcome.UNKNOWN)
        self.assertIsNone(r.staff_id)

    def test_track_disagreement_forces_review(self):
        for _ in range(4):
            self.engine.identify(
                near(self.ali_face, 0.7), quality=good_quality(), source="cctv", camera_id=1, track_id=9
            )
        r = self.engine.identify(
            near(self.ahmed_face, 0.7), quality=good_quality(), source="cctv", camera_id=1, track_id=9
        )
        self.assertEqual(r.outcome, DecisionOutcome.REVIEW)
        self.assertIn("track", r.reason)

    # ── human review (approve / reject) ─────────────────────────────────

    def _pending(self, sim=0.7, source="cctv"):
        from identity.services.engine import record_decision

        result = self.engine.identify(near(self.ahmed_face, sim), quality=good_quality(), source=source)
        return record_decision(result, review_status=ReviewStatus.PENDING)

    def test_approval_marks_attendance_and_learns(self):
        decision = self._pending()
        self.assertTrue(decision.probe_embedding)
        admin = User.objects.create_user(username="hr", password="x")
        before = FaceGalleryEntry.objects.filter(staff=self.ahmed, is_active=True).count()
        with patch("identity.services.gallery.push_gallery_to_ml_async") as push:
            result = attendance_policy.approve_decision(decision, user=admin, staff=self.ahmed)
        self.assertEqual(result["attendance"]["action"], "check_in")
        self.assertTrue(result["gallery"]["added"], result["gallery"])
        push.assert_called_once()
        self.assertEqual(FaceGalleryEntry.objects.filter(staff=self.ahmed, is_active=True).count(), before + 1)
        self.assertEqual(IdentityProfile.objects.get(staff=self.ahmed).confirmed_matches, 1)

    def test_correcting_identity_counts_against_original_candidate(self):
        IdentityProfile.objects.create(staff=self.ahmed)
        decision = self._pending(sim=0.40)
        self.assertEqual(decision.staff_id, self.ahmed.pk)
        admin = User.objects.create_user(username="hr2", password="x")
        attendance_policy.approve_decision(decision, user=admin, staff=self.ali, add_to_gallery=False)
        self.assertEqual(IdentityProfile.objects.get(staff=self.ahmed).rejected_matches, 1)
        self.assertEqual(IdentityProfile.objects.get(staff=self.ali).confirmed_matches, 1)
        self.assertTrue(Attendance.objects.filter(staff=self.ali).exists())

    # ── gallery hygiene ──────────────────────────────────────────────────

    def test_near_duplicate_and_low_quality_faces_are_not_added(self):
        existing = FaceGalleryEntry.objects.filter(staff=self.ahmed).first()
        entry, msg = add_live_entry(staff=self.ahmed, embedding=existing.embedding, quality={"score": 0.9})
        self.assertIsNone(entry)
        self.assertIn("duplicate", msg.lower())
        entry, msg = add_live_entry(staff=self.ahmed, embedding=near(self.ahmed_face, 0.6), quality={"score": 0.2})
        self.assertIsNone(entry)
        self.assertIn("quality", msg.lower())


class IdentityApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(username="hr-admin", password="x", role="HR")
        self.client.force_authenticate(self.user)
        self.staff = Staff.objects.create(full_name="Usman", cnic="33333-3333333-3")

    def test_mode_switch_and_readiness(self):
        res = self.client.post(f"/api/identity/staff/{self.staff.pk}/mode/", {"recognition_mode": "automatic"})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["recognition_mode"], "automatic")
        self.assertFalse(res.data["automatic_readiness"]["ready"])

    def test_reject_decision(self):
        d = IdentityDecision.objects.create(
            source="cctv",
            staff=self.staff,
            outcome=DecisionOutcome.REVIEW,
            review_status=ReviewStatus.PENDING,
        )
        res = self.client.post(f"/api/identity/decisions/{d.pk}/reject/", {"note": "not him"})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data["review_status"], "rejected")
        res = self.client.get("/api/identity/decisions/?review_status=pending")
        self.assertEqual(res.data["count"], 0)
