"""Run: python -m unittest test_ml_fixes  (from ml_services/).

Focused, GPU-free / weight-free tests for the audit fixes: unknown-label handling, plate key
normalisation + date filter, captures.csv lock/atomic write, freeze detection, face gallery
swap under the lock, offline job TTL pruning, ReID fallback policy, calibration, journey
ingest queue and Find-in-Video face coordinate scaling.
"""

from __future__ import annotations

import importlib
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np


# --------------------------------------------------------------------------- unknown labels
class UnknownLabelTests(unittest.TestCase):
    def test_unknown_variants(self):
        from face_recognizer import is_unknown_label

        for label in ("", "  ", "unknown", "Unknown", "person", "face", "unknown:U0007", "UNKNOWN:U0001"):
            self.assertTrue(is_unknown_label(label), label)
        for label in ("Ali Khan", "visitor:12", "U0007"):
            self.assertFalse(is_unknown_label(label), label)


# --------------------------------------------------------------------------- freeze
class FreezeTests(unittest.TestCase):
    def test_low_fps_alone_is_not_a_freeze(self):
        from cam_health.freeze import freeze_score

        self.assertLess(freeze_score(0.6, fps=0.3), 0.85)
        self.assertLess(freeze_score(0.02, fps=0.5), 0.85)  # static scene, not identical

    def test_identical_fingerprints_need_a_streak(self):
        from cam_health.freeze import freeze_score, identical_streak

        s1 = identical_streak(0.0, 0)
        s2 = identical_streak(0.0, s1)
        s3 = identical_streak(0.0, s2)
        self.assertEqual((s1, s2, s3), (1, 2, 3))
        self.assertLess(freeze_score(0.0, streak=s1), 0.85)
        self.assertLess(freeze_score(0.0, streak=s2), 0.85)
        self.assertGreaterEqual(freeze_score(0.0, streak=s3), 0.85)
        self.assertEqual(identical_streak(0.3, 5), 0)

    def test_frame_counter_is_authoritative(self):
        from cam_health.freeze import freeze_score

        self.assertEqual(freeze_score(0.5, frame_seq=10, previous_frame_seq=10), 1.0)
        self.assertLess(freeze_score(0.0, frame_seq=11, previous_frame_seq=10), 0.85)
        self.assertEqual(freeze_score(0.5, frame_ts=100.0, previous_frame_ts=100.0), 1.0)
        self.assertLess(freeze_score(0.0, frame_ts=101.0, previous_frame_ts=100.0), 0.85)

    def test_analyzer_streak_and_alerts(self):
        from cam_health import analyze_camera_health

        rng = np.random.default_rng(0)
        frame = rng.integers(0, 255, (120, 160, 3), dtype=np.uint8)
        first = analyze_camera_health(frame, fps=0.5)
        fp = first["image"]["fingerprint"]
        types_ = lambda r: {a["alert_type"] for a in r["alerts"]}  # noqa: E731
        self.assertNotIn("frozen_frame", types_(first))
        streak = 0
        res = first
        for _ in range(3):
            res = analyze_camera_health(frame, previous_fingerprint=fp, fps=0.5,
                                        previous_identical_streak=streak)
            streak = res["stream"]["identical_streak"]
        self.assertEqual(streak, 3)
        self.assertIn("frozen_frame", types_(res))
        one = analyze_camera_health(frame, previous_fingerprint=fp, fps=0.5)
        self.assertNotIn("frozen_frame", types_(one))
        self.assertIn("possible_frozen_frame", types_(one))


# --------------------------------------------------------------------------- face gallery swap
def _fake_db():
    from face_recognizer import KnownFaceDB, TrackRecognitionCache, UnknownFaceCache, _FaissGallery

    db = KnownFaceDB.__new__(KnownFaceDB)
    db.threshold = 0.5
    db.known = []
    db.enrollment_min_quality = 0.0
    db.faiss_min_embeddings = 0
    db.faiss_top_k = 5
    db._lock = threading.Lock()
    db._build_lock = threading.Lock()
    db._replace_pending = False
    db._faiss = _FaissGallery()
    db.unknown_cache = UnknownFaceCache()
    db.track_cache = TrackRecognitionCache()
    db.embedding_dim = 0  # no engine in unit tests: accept any vector size
    db.model = "test"
    return db


class GallerySwapTests(unittest.TestCase):
    def test_reload_never_exposes_an_empty_gallery(self):
        db = _fake_db()
        db.apply_db_embeddings([{"identity": "Ali", "embedding": [1.0, 0.0]}])
        db.track_cache.put("cam", 1, identity="unknown:U0001", score=0.0, embedding=[])

        building = threading.Event()
        release = threading.Event()
        real_build = db._build_index

        def slow_build(known):
            building.set()
            release.wait(2)
            return real_build(known)

        db._build_index = slow_build  # type: ignore[method-assign]
        db.reload()
        t = threading.Thread(
            target=db.apply_db_embeddings,
            args=([{"identity": "Bilal", "embedding": [0.0, 1.0]}],),
        )
        t.start()
        self.assertTrue(building.wait(2))
        # While the new gallery is being built, matching still sees the old one.
        with db._lock:
            self.assertEqual([r.identity for r in db.known], ["Ali"])
        result = db.recognize_feature(np.array([[1.0, 0.0]], dtype=np.float32), use_unknown_cache=False)
        self.assertEqual(result.identity, "Ali")
        release.set()
        t.join(2)
        self.assertEqual([r.identity for r in db.known], ["Bilal"])
        self.assertIsNone(db.track_cache.get("cam", 1))  # stale track identities cleared
        self.assertEqual(
            db.recognize_feature(np.array([[0.0, 1.0]], dtype=np.float32), use_unknown_cache=False).identity,
            "Bilal",
        )

    def test_apply_without_reload_appends(self):
        db = _fake_db()
        db.apply_db_embeddings([{"identity": "Ali", "embedding": [1.0, 0.0]}])
        db.apply_db_embeddings([{"identity": "Bilal", "embedding": [0.0, 1.0]}])
        self.assertEqual(sorted(r.identity for r in db.known), ["Ali", "Bilal"])
        self.assertEqual(db.replace_embeddings([{"identity": "Zara", "embedding": [1.0, 1.0]}]), 1)
        self.assertEqual([r.identity for r in db.known], ["Zara"])

    def test_offline_lookup_does_not_mint_unknown_ids(self):
        db = _fake_db()
        db.apply_db_embeddings([{"identity": "Ali", "embedding": [1.0, 0.0]}])
        res = db.recognize_feature(np.array([[0.0, 1.0]], dtype=np.float32), use_unknown_cache=False)
        self.assertEqual(res.identity, "unknown")
        self.assertEqual(db.unknown_cache.size, 0)

    def test_vectors_of_another_model_are_skipped(self):
        db = _fake_db()
        db.embedding_dim = 4
        kept = db.replace_embeddings(
            [
                {"identity": "Ali", "embedding": [1.0, 0.0, 0.0, 0.0]},
                {"identity": "Old SFace", "embedding": [0.1] * 128},
            ]
        )
        self.assertEqual(kept, 1)
        self.assertEqual([r.identity for r in db.known], ["Ali"])

    def test_cosine_of_different_sizes_never_matches(self):
        from face_recognizer import cosine

        self.assertEqual(cosine([1.0, 0.0], [1.0, 0.0, 0.0]), -1.0)
        self.assertAlmostEqual(cosine([2.0, 0.0], [1.0, 0.0]), 1.0)

    def test_unknown_cache_reuses_temp_id_by_cosine(self):
        from face_recognizer import UnknownFaceCache

        cache = UnknownFaceCache(match_threshold=0.5)
        first, _ = cache.resolve(np.array([1.0, 0.0, 0.0]))
        again, score = cache.resolve(np.array([0.9, 0.1, 0.0]))
        other, _ = cache.resolve(np.array([0.0, 0.0, 1.0]))
        self.assertEqual(first, again)
        self.assertGreater(score, 0.5)
        self.assertNotEqual(first, other)


# --------------------------------------------------------------------------- job TTL pruning
class JobPruneTests(unittest.TestCase):
    def _check(self, mod, make_row):
        root = Path(tempfile.mkdtemp(prefix=f"{mod.__name__}-"))
        with mock.patch.object(mod, "_TMP", root), mock.patch.dict(mod._JOBS, clear=True):
            old_dir = root / "old"
            old_dir.mkdir()
            new_dir = root / "new"
            new_dir.mkdir()
            run_dir = root / "running"
            run_dir.mkdir()
            orphan = root / "orphan"
            orphan.mkdir()
            now = time.time()
            ancient = now - 10 * 3600
            for p in (old_dir, run_dir, orphan):
                os.utime(p, (ancient, ancient))
            mod._JOBS["old"] = make_row("old", "done", ancient, old_dir)
            mod._JOBS["new"] = make_row("new", "error", now, new_dir)
            mod._JOBS["run"] = make_row("run", "running", ancient, run_dir)
            removed = mod.prune_jobs(now=now, ttl_sec=6 * 3600)
            self.assertEqual(removed, 1)
            self.assertEqual(sorted(mod._JOBS), ["new", "run"])
            self.assertFalse(old_dir.exists())
            self.assertFalse(orphan.exists())  # unreferenced + older than TTL
            self.assertTrue(new_dir.exists())
            self.assertTrue(run_dir.exists())  # running jobs are never touched
        return root

    def test_search_jobs(self):
        import video_search_jobs as mod

        self._check(mod, lambda jid, st, ts, d: {
            "job_id": jid, "status": st, "updated_at": ts, "work_dir": str(d)})

    def test_analyze_jobs_delete_outputs(self):
        import video_analyze_jobs as mod

        outputs = {}

        def row(jid, st, ts, d):
            out = d / f"{jid}_tagged.mp4"
            out.write_bytes(b"x")
            os.utime(out, (ts, ts))
            outputs[jid] = out
            return {"job_id": jid, "status": st, "updated_at": ts, "work_dir": str(d),
                    "output_path": str(out)}

        self._check(mod, row)
        self.assertFalse(outputs["old"].exists())
        self.assertTrue(outputs["run"].exists())

    def test_prune_never_deletes_outside_tmp(self):
        import video_analyze_jobs as mod

        root = Path(tempfile.mkdtemp(prefix="vaj-root-"))
        outside = Path(tempfile.mkdtemp(prefix="vaj-outside-")) / "keep.mp4"
        outside.write_bytes(b"x")
        with mock.patch.object(mod, "_TMP", root), mock.patch.dict(mod._JOBS, clear=True):
            mod._JOBS["x"] = {"job_id": "x", "status": "done", "updated_at": 0,
                              "output_path": str(outside), "work_dir": str(outside.parent)}
            mod.prune_jobs(now=time.time(), ttl_sec=60)
        self.assertTrue(outside.exists())

    def test_analyze_output_goes_under_tmp(self):
        import video_analyze_jobs as mod

        root = Path(tempfile.mkdtemp(prefix="vaj-out-"))
        src = Path(tempfile.mkdtemp(prefix="vaj-src-")) / "clip.mp4"
        with mock.patch.object(mod, "_TMP", root), mock.patch.dict(mod._JOBS, clear=True), \
                mock.patch.object(mod, "_EXECUTOR") as executor:
            job_id = mod.start_analyze_job(str(src), person=True, phone=False, match_staff=False,
                                           sample_fps=1.0, cleanup_video=False)
            out = Path(mod._JOBS[job_id]["output_path"])
            self.assertEqual(out.parent, root / "outputs")
            self.assertNotEqual(out.parent, src.parent)
            self.assertTrue(executor.submit.called)


# --------------------------------------------------------------------------- ReID policy
class ReidPolicyTests(unittest.TestCase):
    def setUp(self):
        import reid_extractor as rx

        self.rx = rx
        self._saved = (rx._osnet_model, rx._osnet_failed, rx._osnet_device)
        rx._osnet_model, rx._osnet_failed = None, False
        self.crop = np.random.default_rng(1).integers(0, 255, (160, 64, 3), dtype=np.uint8)

    def tearDown(self):
        self.rx._osnet_model, self.rx._osnet_failed, self.rx._osnet_device = self._saved

    def test_strict_osnet_failure_returns_empty(self):
        rx = self.rx
        with mock.patch.dict(os.environ, {"ML_REID_BACKEND": "osnet", "ML_REID_ALLOW_HANDCRAFTED_FALLBACK": "0"}), \
                mock.patch.object(rx, "_resolve_osnet_weights", return_value=None):
            self.assertEqual(rx.extract_reid_embedding(self.crop), [])
            self.assertEqual(rx.extract_reid_embeddings([self.crop, self.crop]), [[], []])
            self.assertEqual(rx.reid_model_name(), "")

    def test_fallback_flag_allows_handcrafted(self):
        rx = self.rx
        with mock.patch.dict(os.environ, {"ML_REID_BACKEND": "osnet", "ML_REID_ALLOW_HANDCRAFTED_FALLBACK": "1"}), \
                mock.patch.object(rx, "_resolve_osnet_weights", return_value=None):
            vec = rx.extract_reid_embedding(self.crop)
            self.assertEqual(len(vec), rx.REID_DIM)
            batch = rx.extract_reid_embeddings([self.crop, None, self.crop])
            # First crop is no longer swallowed by the model-loading attempt.
            self.assertEqual([len(v) for v in batch], [rx.REID_DIM, 0, rx.REID_DIM])
            self.assertEqual(rx.reid_model_name(), "handcrafted")

    def test_parts_backend_is_handcrafted(self):
        rx = self.rx
        with mock.patch.dict(os.environ, {"ML_REID_BACKEND": "parts"}):
            vec, model = rx.extract_reid_embedding_tagged(self.crop)
            self.assertEqual((len(vec), model), (rx.REID_DIM, "handcrafted"))

    def test_lazy_load_runs_once_across_threads(self):
        rx = self.rx
        calls = []

        def fake_weights():
            calls.append(1)
            time.sleep(0.05)
            return None

        with mock.patch.dict(os.environ, {"ML_REID_BACKEND": "osnet"}), \
                mock.patch.object(rx, "_resolve_osnet_weights", side_effect=fake_weights):
            threads = [threading.Thread(target=rx._load_osnet) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(2)
        self.assertEqual(len(calls), 1)


# --------------------------------------------------------------------------- calibration
class CalibrationTests(unittest.TestCase):
    def test_requires_both_lists(self):
        from face_calibration import suggest_threshold

        self.assertIsNone(suggest_threshold([0.8, 0.9], [])["threshold"])
        self.assertIsNone(suggest_threshold([], [0.1])["threshold"])

    def test_min_half_total_error_and_alias(self):
        from face_calibration import suggest_threshold

        out = suggest_threshold([0.7, 0.8, 0.9], [0.1, 0.2, 0.3], target_far=0.0)
        self.assertEqual(out["min_half_total_error"], 0.0)
        self.assertEqual(out["eer"], out["min_half_total_error"])
        self.assertEqual(out["eer_threshold"], out["min_half_total_error_threshold"])
        self.assertEqual(out["min_half_total_error_threshold"], 0.7)


# --------------------------------------------------------------------------- journey sender
def _import_journey_manager():
    """journey_manager without its heavy deps (YOLO / live stream are stubbed)."""
    fake_pipeline = types.ModuleType("journey_pipeline")
    fake_pipeline.JourneyCameraPipeline = object
    fake_live = types.ModuleType("live_stream")
    fake_live.get_live_manager = lambda: None
    with mock.patch.dict(sys.modules, {"journey_pipeline": fake_pipeline, "live_stream": fake_live}):
        sys.modules.pop("journey_manager", None)
        mod = importlib.import_module("journey_manager")
    sys.modules.pop("journey_manager", None)
    return mod


class JourneySenderTests(unittest.TestCase):
    def test_bounded_queue_drops_oldest(self):
        jm = _import_journey_manager()
        gate = threading.Event()
        sent = []

        def post(payload):
            gate.wait(2)
            sent.append(payload["i"])

        sender = jm._ObservationSender(post, max_size=3)
        with self.assertLogs(jm.logger, level="WARNING") as logs:
            for i in range(10):
                sender.submit({"i": i})
        stats = sender.stats()
        self.assertLessEqual(stats["queued"], 3)
        self.assertGreaterEqual(stats["dropped_total"], 6)
        self.assertTrue(any("dropped" in line for line in logs.output))
        gate.set()
        deadline = time.monotonic() + 2
        while sender.stats()["queued"] and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.05)
        self.assertEqual(sent[-3:], [7, 8, 9])  # newest kept

    def test_manager_singleton_is_locked(self):
        jm = _import_journey_manager()
        with mock.patch.object(jm, "JourneyManager", side_effect=lambda: (time.sleep(0.05), object())[1]) as ctor:
            got = []
            threads = [threading.Thread(target=lambda: got.append(jm.get_journey_manager())) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(2)
        self.assertEqual(ctor.call_count, 1)
        self.assertEqual(len({id(g) for g in got}), 1)


# --------------------------------------------------------------------------- find-in-video face
class SearchFaceScaleTests(unittest.TestCase):
    def test_face_scaled_back_to_original(self):
        from video_search_face import _scale_face_to_original

        face = np.array([20, 40, 60, 80] + [10] * 10 + [0.9], dtype=np.float32)
        out = _scale_face_to_original(face, 2.0)
        self.assertEqual(out[:4].tolist(), [10, 20, 30, 40])
        self.assertEqual(out[4:14].tolist(), [5] * 10)
        self.assertAlmostEqual(float(out[14]), 0.9, places=5)  # score untouched
        self.assertEqual(face[0], 20)  # input not mutated


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------------------------------- face match pass mark / margin
class FaceMatchMarginTests(unittest.TestCase):
    def test_pick_identity_rules(self):
        from face_recognizer import _pick_identity

        # Below the pass mark -> unknown (weak stranger-vs-staff scores).
        self.assertEqual(_pick_identity([("person-b", 0.42)], threshold=0.5, margin=0.08)[0], "unknown")
        # Clear match well above the pass mark and the runner-up -> identified.
        self.assertEqual(
            _pick_identity([("person-a", 0.67), ("person-b", 0.30)], threshold=0.5, margin=0.08),
            ("person-a", 0.67),
        )
        # Above the pass mark but too close to another enrolled person -> unknown.
        self.assertEqual(
            _pick_identity([("person-a", 0.55), ("person-b", 0.50)], threshold=0.5, margin=0.08)[0], "unknown"
        )
        # Several vectors of the SAME person do not count as a runner-up.
        self.assertEqual(
            _pick_identity([("person-a", 0.60), ("person-a", 0.58), ("person-b", 0.20)], threshold=0.5, margin=0.08)[0],
            "person-a",
        )
        self.assertEqual(_pick_identity([], threshold=0.5, margin=0.08)[0], "unknown")

    def test_gallery_match_uses_margin(self):
        import numpy as np

        db = _fake_db()
        db.match_margin = 0.08
        db.apply_db_embeddings(
            [
                {"identity": "person-a", "embedding": [1.0, 0.0, 0.0]},
                {"identity": "person-b", "embedding": [0.0, 1.0, 0.0]},
            ]
        )
        clear = np.array([0.9, 0.1, 0.42], dtype=np.float32)  # ~0.90 person-a, ~0.10 person-b
        self.assertEqual(db._match_feature(clear)[0], "person-a")
        between = np.array([0.7, 0.7, 0.1], dtype=np.float32)  # ~0.70 for both -> no clear winner
        self.assertEqual(db._match_feature(between)[0], "unknown")


class LargeGalleryMarginTests(unittest.TestCase):
    """600+ identities × many photos each: FAISS path, exact runner-up, no hard-coded people."""

    def test_large_gallery_identifies_and_rejects_lookalikes(self):
        import time

        import numpy as np
        from face_recognizer import _FAISS_AVAILABLE

        rng = np.random.default_rng(7)
        dim, people, photos = 128, 650, 30
        centers = rng.normal(size=(people, dim)).astype(np.float32)
        centers /= np.linalg.norm(centers, axis=1, keepdims=True)
        rows = []
        for i in range(people):
            for _ in range(photos):
                v = centers[i] + rng.normal(scale=0.03, size=dim).astype(np.float32)
                rows.append({"identity": f"staff-{i}", "embedding": v.tolist()})
        # A lookalike pair: staff-1 sits right next to staff-0.
        twin = centers[0] * 0.98 + rng.normal(scale=0.01, size=dim).astype(np.float32)
        twin /= np.linalg.norm(twin)
        rows = [r for r in rows if r["identity"] != "staff-1"]
        for _ in range(photos):
            rows.append({"identity": "staff-1", "embedding": (twin + rng.normal(scale=0.005, size=dim)).tolist()})

        db = _fake_db()
        db.match_margin = 0.08
        db.faiss_min_embeddings = 500
        db.apply_db_embeddings(rows)
        # With faiss installed the index is used; without it (current servers) the vectorised
        # linear matcher must give the same answers.
        method_expected = "faiss" if _FAISS_AVAILABLE else "linear"
        self.assertEqual(db._faiss.ready, _FAISS_AVAILABLE)

        # Every distinct person is found among 650.
        for i in (5, 123, 400, 649):
            probe = centers[i] + rng.normal(scale=0.03, size=dim).astype(np.float32)
            name, score, method = db._match_feature(probe)
            self.assertEqual((name, method), (f"staff-{i}", method_expected))
            self.assertGreaterEqual(score, 0.5)
        # Lookalikes: 30 photos of staff-0 fill the nearest 30 vectors; the runner-up
        # (staff-1) is still found, so the face is not given to either of them.
        name, _score, _ = db._match_feature(centers[0])
        self.assertEqual(name, "unknown")
        # A stranger nobody enrolled stays unknown.
        stranger = rng.normal(size=dim).astype(np.float32)
        self.assertEqual(db._match_feature(stranger)[0], "unknown")
        # Speed: ~19,500 enrolled vectors must not cost a Python loop per face.
        db._match_feature(centers[3])  # warm the cached matrix
        t0 = time.perf_counter()
        for _ in range(50):
            db._match_feature(centers[3])
        per_face_ms = (time.perf_counter() - t0) / 50 * 1000
        self.assertLess(per_face_ms, 25.0, f"{per_face_ms:.1f} ms per face")
