"""ML nodes that start late or restart get the staff face gallery pushed again."""

from unittest import mock

from django.test import SimpleTestCase

from ml.client import MLServiceError, ml_face_counts
from ml.face_sync import ensure_ml_faces_loaded

A, B, C = "http://ml-a:8100", "http://ml-b:8100", "http://ml-c:8100"
ROWS = [{"identity": "person-a", "embedding": [0.1, 0.2]}, {"identity": "person-b", "embedding": [0.3, 0.4]}]


class FaceCountTests(SimpleTestCase):
    def test_counts_per_node(self):
        def health(base):
            if base == C:
                raise MLServiceError("down", 503)
            return {"face_matching": {"enrolled_vectors": 0 if base == A else 31}}

        with mock.patch("ml.client.known_ml_base_urls", return_value=[A, B, C]), mock.patch(
            "ml.client.ml_health_at", side_effect=health
        ):
            self.assertEqual(ml_face_counts(), {A: 0, B: 31, C: None})

    def test_missing_field_is_unknown_not_empty(self):
        with mock.patch("ml.client.known_ml_base_urls", return_value=[A]), mock.patch(
            "ml.client.ml_health_at", return_value={"status": "ok"}
        ):
            self.assertEqual(ml_face_counts(), {A: None})


class EnsureFacesLoadedTests(SimpleTestCase):
    def test_all_nodes_loaded_does_not_read_db_or_push(self):
        with mock.patch("ml.client.ml_face_counts", return_value={A: 31, B: 31}), mock.patch(
            "ml.face_sync.collect_db_face_embeddings"
        ) as collect, mock.patch("ml.client.ml_reload_faces_all") as push:
            out = ensure_ml_faces_loaded()
        collect.assert_not_called()
        push.assert_not_called()
        self.assertEqual(out["pushed"], 0)

    def test_pushes_only_to_empty_nodes(self):
        with mock.patch("ml.client.ml_face_counts", return_value={A: 0, B: 31, C: None}), mock.patch(
            "ml.face_sync.collect_db_face_embeddings", return_value=ROWS
        ), mock.patch("ml.client.ml_reload_faces_all", return_value={"ok_count": 1}) as push:
            out = ensure_ml_faces_loaded()
        push.assert_called_once_with(ROWS, urls=[A])
        self.assertEqual((out["empty"], out["unreachable"], out["pushed"]), (1, 1, 1))

    def test_nothing_enrolled_means_empty_gallery_is_correct(self):
        with mock.patch("ml.client.ml_face_counts", return_value={A: 0}), mock.patch(
            "ml.face_sync.collect_db_face_embeddings", return_value=[]
        ), mock.patch("ml.client.ml_reload_faces_all") as push:
            ensure_ml_faces_loaded()
        push.assert_not_called()

    def test_reload_targets_given_urls_only(self):
        from ml.client import ml_reload_faces_all

        ok = mock.Mock(status_code=200, content=b"{}", json=lambda: {})
        with mock.patch("ml.client.known_ml_base_urls", return_value=[A, B]), mock.patch(
            "ml.client._request_at", return_value=ok
        ) as req:
            res = ml_reload_faces_all(ROWS, urls=[B])
        self.assertEqual([c.args[0] for c in req.call_args_list], [B])
        self.assertEqual((res["ok_count"], res["total"]), (1, 1))
