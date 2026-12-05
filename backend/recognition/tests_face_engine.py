"""Backend face engine = HTTP client of the ML node's GPU engine; CCTV attendance from live face tracks.

No face model and no ML node needed: ``ml_analyze_faces`` / live detections are faked.
"""

from __future__ import annotations

import tempfile
from collections import deque
from pathlib import Path
from unittest import mock

import cv2
import numpy as np
from django.test import SimpleTestCase, TestCase, override_settings

from ml.client import MLServiceError
from recognition.models import FaceEnrollment
from recognition.services import cctv_worker
from recognition.services.face_engine import FaceEngine, FaceEngineUnavailable, RemoteFace
from recognition.services.gallery_index import collect_face_gallery, invalidate_gallery
from users.models import Attendance, Staff

RNG = np.random.default_rng(3)


def _unit(vec):
    vec = np.asarray(vec, dtype=np.float32)
    return vec / np.linalg.norm(vec)


def _face(embedding, *, bbox=(100, 100, 260, 300), liveness=None, yaw=3.0):
    face = {
        "bbox": list(bbox),
        "kps": [[120, 150], [220, 150], [170, 200], [130, 250], [210, 250]],
        "det_score": 0.9,
        "embedding": [float(v) for v in embedding],
        "pose": {"yaw": yaw, "pitch": 2.0, "bucket": "front"},
        "quality": {"passed": True, "det_score": 0.9, "face_area_ratio": 0.1, "blur_score": 120.0,
                    "exposure": 120.0, "checks": {}, "message": "Face quality acceptable"},
    }
    if liveness is not None:
        face["liveness"] = liveness
    return face


def _analysis(*faces, variants=None):
    return {"model": "insightface_buffalo_l", "embedding_dim": 512, "faces": list(faces),
            "variant_embeddings": variants or [], "liveness_available": True}


IMAGE = np.full((480, 640, 3), 120, dtype=np.uint8)


class RemoteFaceTests(SimpleTestCase):
    def test_shaped_like_an_insightface_face(self):
        face = RemoteFace(_face(np.ones(512), yaw=-20.0))
        self.assertEqual(face.bbox.tolist(), [100.0, 100.0, 260.0, 300.0])
        self.assertEqual(face.embedding.shape, (512,))
        self.assertEqual(face.kps.shape, (5, 2))
        self.assertAlmostEqual(face.yaw, -20.0)
        self.assertAlmostEqual(float(face.pose[0]), 2.0)  # InsightFace order: pitch, yaw, roll


class EngineUnavailableTests(SimpleTestCase):
    def test_ml_down_is_a_503_not_a_crash(self):
        with mock.patch("ml.client.ml_analyze_faces", side_effect=MLServiceError("down", 503)):
            with self.assertRaises(FaceEngineUnavailable) as ctx:
                FaceEngine().detect_faces(IMAGE)
        self.assertEqual(ctx.exception.status_code, 503)

    def test_ml_input_error_is_a_value_error(self):
        with mock.patch("ml.client.ml_analyze_faces", side_effect=MLServiceError("too large", 413)):
            with self.assertRaises(ValueError):
                FaceEngine().detect_faces(IMAGE)


@override_settings(RECOGNITION_REQUIRE_LIVENESS=True, ATTENDANCE_WEBCAM_SIMILARITY_THRESHOLD=0.45)
class IdentifyTests(TestCase):
    def setUp(self):
        self.staff = Staff.objects.create(full_name="Alice")
        self.vec = _unit(RNG.normal(size=512))
        FaceEnrollment.objects.create(
            staff=self.staff, dataset_folder="d/a", is_trained=True, embedding=self.vec.tolist(),
            embeddings=[self.vec.tolist()] * 3,
        )
        invalidate_gallery()
        self.addCleanup(invalidate_gallery)

    def _identify(self, analysis):
        with mock.patch("ml.client.ml_analyze_faces", return_value=analysis) as call:
            result = FaceEngine().identify_from_image(IMAGE, source="webcam")
        return result, call

    def test_live_matching_face_is_recognised_in_one_ml_call(self):
        live = {"passed": True, "skipped": False, "score": 0.9}
        result, call = self._identify(_analysis(_face(self.vec, liveness=live)))
        self.assertTrue(result["matched"])
        self.assertEqual(result["staff_id"], self.staff.pk)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.kwargs["liveness"], "webcam")
        self.assertTrue(call.call_args.kwargs["enhance"])

    def test_without_a_liveness_model_nothing_is_marked(self):
        skipped = {"passed": True, "skipped": True, "score": None}
        result, _ = self._identify(_analysis(_face(self.vec, liveness=skipped)))
        self.assertFalse(result["matched"])
        self.assertTrue(result["liveness_unavailable"])

    def test_spoof_is_refused(self):
        spoof = {"passed": False, "skipped": False, "score": 0.1, "message": "Spoof detected"}
        result, _ = self._identify(_analysis(_face(self.vec, liveness=spoof)))
        self.assertFalse(result["matched"])
        self.assertTrue(result["spoof"])

    def test_no_face(self):
        result, _ = self._identify(_analysis())
        self.assertFalse(result["matched"])
        self.assertEqual(result["message"], "No face detected")


class TrainingTests(TestCase):
    def test_trains_from_lighting_variant_embeddings(self):
        staff = Staff.objects.create(full_name="Bob")
        enrollment = FaceEnrollment.objects.create(staff=staff, dataset_folder="d/b")
        vec = _unit(RNG.normal(size=512))
        folder = Path(tempfile.mkdtemp())
        for i in range(3):
            cv2.imwrite(str(folder / f"face_{i:03d}.jpg"), IMAGE)
        variants = [vec.tolist()] * 4  # original + gamma ×2 + CLAHE
        with mock.patch("ml.client.ml_analyze_faces", return_value=_analysis(_face(vec), variants=variants)) as call, \
                mock.patch("identity.services.gallery.rebuild_enrollment_entries"), \
                mock.patch("ml.face_sync.push_face_embeddings_to_ml") as push:
            result = FaceEngine().train_enrollment(enrollment, folder, required=3)
        self.assertTrue(result["trained"], result)
        self.assertEqual(result["vectors"], 12)
        self.assertTrue(all(c.kwargs["variants"] for c in call.call_args_list))
        push.assert_called_once()
        enrollment.refresh_from_db()
        self.assertEqual(len(enrollment.embedding), 512)


class OneGalleryTests(TestCase):
    def test_enrollments_and_current_model_photo_vectors_only(self):
        a, b = Staff.objects.create(full_name="A"), Staff.objects.create(full_name="B")
        FaceEnrollment.objects.create(staff=a, dataset_folder="x", is_trained=True, embedding=_unit(RNG.normal(size=512)).tolist())
        b.face_embeddings = [
            {"image_key": "p1.jpg", "embedding": _unit(RNG.normal(size=512)).tolist(), "model": "insightface_buffalo_l"},
            {"image_key": "p2.jpg", "embedding": _unit(RNG.normal(size=128)).tolist(), "model": "sface"},
        ]
        b.save()
        keys = [key for key, vec in collect_face_gallery()]
        self.assertIn(f"staff-{a.pk}", keys)
        self.assertEqual(keys.count(f"staff-{b.pk}"), 1)  # the SFace vector is not in the gallery
        self.assertTrue(all(vec.size == 512 for _key, vec in collect_face_gallery()))


@override_settings(ATTENDANCE_CCTV_SIMILARITY_THRESHOLD=0.38)
class CctvLiveTrackTests(TestCase):
    """The CCTV worker votes on the ML node's live face tracks and punches through the one engine."""

    def setUp(self):
        for name in ("release_db", "close_old_connections"):
            patcher = mock.patch.object(cctv_worker, name, lambda: None)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.staff = Staff.objects.create(full_name="Ahmed")
        self.manager = cctv_worker.CCTVWorkerManager()
        self.manager._resolve_staff_id = lambda label: self.staff.pk if label == "Ahmed" else None
        self.state = cctv_worker.CameraRuntimeState(camera_id=7, name="Gate")
        self.frame = np.full((720, 1280, 3), 100, dtype=np.uint8)
        for target, value in (
            ("_fetch_camera_jpeg", lambda camera, evidence: (self.frame, "")),
            ("save_detection_snapshot", lambda **kw: None),
        ):
            patcher = mock.patch.object(cctv_worker, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        sample = mock.patch("recognition.services.face_samples.save_sample")
        self.save_sample = sample.start()
        self.addCleanup(sample.stop)
        live = mock.patch(
            "recognition.services.face_engine.FaceEngine.check_liveness",
            return_value={"passed": True, "skipped": False},
        )
        self.liveness = live.start()
        self.addCleanup(live.stop)

    def _payload(self, label="Ahmed", score=0.62, track=4, embedding=True):
        return {
            "frame_width": 1280,
            "frame_height": 720,
            "detections": [
                {"class_id": 0, "class_name": "person", "label": label, "track_id": track,
                 "bbox": [100, 50, 300, 600], "face_match_score": score,
                 "face_embedding": [0.1] * 512 if embedding else []},
                {"class_id": 2, "class_name": "car", "label": "car", "track_id": 9, "bbox": [0, 0, 5, 5]},
            ],
        }

    def _poll(self, n, now=1000.0, **kw):
        for i in range(n):
            self.manager.process_detections(self.state, self._payload(**kw), now + i, cooldown=120)

    def test_confirmed_track_punches_once(self):
        self._poll(2)
        self.assertFalse(Attendance.objects.exists())  # 2/3 votes: still confirming
        self.assertEqual(self.state.last_events[0]["attendance"]["action"], "pending")
        self._poll(3, now=1002.0)
        self.assertEqual(Attendance.objects.filter(staff=self.staff).count(), 1)
        punch = [e for e in self.state.last_events if (e.get("attendance") or {}).get("action") == "check_in"]
        self.assertEqual(len(punch), 1)
        self.liveness.assert_called_once()
        self.assertEqual(self.save_sample.call_args.kwargs["suggested_key"], f"staff-{self.staff.pk}")

    def test_second_track_within_cooldown_is_ignored(self):
        self._poll(3)
        self._poll(3, now=1010.0, track=5)
        self.assertEqual(Attendance.objects.filter(staff=self.staff).count(), 1)
        self.assertEqual(self.state.last_events[0]["attendance"]["action"], "ignored")

    def test_spoof_on_proof_frame_never_punches(self):
        self.liveness.return_value = {"passed": False, "skipped": False, "message": "Spoof detected"}
        self._poll(4)
        self.assertFalse(Attendance.objects.exists())

    def test_low_score_and_faceless_polls_never_vote(self):
        self._poll(5, score=0.2)
        self._poll(5, now=2000.0, track=6, embedding=False)
        self.assertFalse(Attendance.objects.exists())

    def test_unknown_track_is_recorded_once(self):
        with mock.patch("recognition.services.reviews.record_unknown") as unknown:
            self._poll(6, label="unknown:U0001", score=0.1)
        unknown.assert_called_once()
        self.assertEqual(self.state.last_events[0]["message"], "Unknown face")

    def test_track_votes_tally_needs_a_clear_majority(self):
        track = cctv_worker.TrackVotes(track_id=1, votes=deque([(1, 0.6), (2, 0.6), (1, 0.6), (2, 0.6)], maxlen=6))
        leader, agree, majority, _ = track.tally()
        self.assertEqual(agree, 2)
        self.assertFalse(majority)

    def test_bbox_is_scaled_to_the_proof_frame(self):
        self.assertEqual(cctv_worker._scaled_bbox([100, 50, 300, 600], (1280, 720), (1440, 2560, 3)), [200.0, 100.0, 600.0, 1200.0])

    def test_redact_hides_keys_and_credentials(self):
        text = cctv_worker.redact("GET http://u:p@10.0.0.5/live/x?key=SECRET&rtsp_url=rtsp://a:b@c")
        self.assertNotIn("SECRET", text)
        self.assertNotIn("u:p@", text)


class StaffPhotoClarityTests(SimpleTestCase):
    """Staff photo check: only "no face found" and "blurred" reject a photo; everything else passes."""

    @staticmethod
    def _sharp():
        # textured photo so the face crop is sharp
        return np.random.default_rng(1).integers(0, 255, size=(480, 640, 3), dtype=np.uint8)

    def _check(self, *faces, image=None):
        with mock.patch("ml.client.ml_analyze_faces", return_value=_analysis(*faces)):
            return FaceEngine().check_clarity(self._sharp() if image is None else image)

    @staticmethod
    def _f(bbox=(200, 120, 400, 380), det_score=0.85, **extra):
        face = _face(_unit(RNG.normal(size=512)), bbox=bbox)
        face["det_score"] = det_score
        face.update(extra)
        return face

    def test_clear_face_passes(self):
        result = self._check(self._f())
        self.assertTrue(result["passed"], result["message"])

    def test_no_longer_rejected_as_covered_small_or_crowded(self):
        for face_set in (
            [self._f(det_score=0.55)],                       # low detector confidence
            [self._f(embedding_norm=12.0)],                  # short raw embedding
            [self._f(bbox=(300, 200, 340, 250))],            # small face
            [self._f(), self._f(bbox=(20, 20, 200, 260))],   # second person
        ):
            result = self._check(*face_set)
            self.assertTrue(result["passed"], result["message"])

    def test_no_face_is_rejected(self):
        result = self._check()
        self.assertFalse(result["passed"])
        self.assertIn("No face found", result["message"])

    def test_blurred_face_is_rejected(self):
        flat = np.full((480, 640, 3), 120, dtype=np.uint8)  # no detail at all = blurred
        result = self._check(self._f(), image=flat)
        self.assertFalse(result["passed"])
        self.assertIn("blurred", result["message"])
