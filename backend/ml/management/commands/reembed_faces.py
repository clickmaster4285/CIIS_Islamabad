"""One-time switch to the single face model (InsightFace buffalo_l, 512-d, on the ML node's GPU).

    python manage.py reembed_faces --dry-run    # report what would change
    python manage.py reembed_faces              # do it

1. Re-extracts every staff photo embedding through the ML node (``/faces/extract``), replacing the
   old SFace (128-d) vectors in ``Staff.face_embeddings``.
2. Deletes stored vectors of the retired model, which can never be compared with the new one:
   identity gallery rows tagged ``sface_2021dec``, journey observations / journey people / open
   unknown-face clusters whose vectors are not the new size.
3. Pushes the one staff gallery to every ML node.

Webcam enrollments (FaceEnrollment) and visitor faces were already InsightFace buffalo_l and stay.
The ML node must be running (on its GPU) for step 1.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError


def _vector_size(value) -> int:
    return len(value) if isinstance(value, list) else 0


class Command(BaseCommand):
    help = "Re-embed staff photos with the ML node's face model and drop vectors of the old SFace model."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Only report what would change.")
        parser.add_argument("--dim", type=int, default=512, help="Embedding size of the current model (default 512).")

    def handle(self, *args, **opts):
        from identity.models import ClusterStatus, FaceGalleryEntry, PersonObservation, UnknownCluster
        from identity.services.gallery import LEGACY_SFACE_MODEL
        from ml.client import MLServiceError, ml_service_enabled
        from ml.face_sync import enroll_all_staff_faces, push_face_embeddings_to_ml
        from person_journey.models import JourneyPerson
        from recognition.services.gallery_index import invalidate_gallery

        dry = bool(opts["dry_run"])
        dim = int(opts["dim"])
        if not dry and not ml_service_enabled():
            raise CommandError("No ML node configured (ML_SERVICE_URL / active ML RemoteServer): cannot re-embed photos.")

        old_gallery = FaceGalleryEntry.objects.filter(model_name=LEGACY_SFACE_MODEL)
        old_obs = [o.pk for o in PersonObservation.objects.only("id", "face_embedding") if _vector_size(o.face_embedding) not in (0, dim)]
        old_people = [
            p.pk for p in JourneyPerson.objects.only("id", "face_embedding") if _vector_size(p.face_embedding) not in (0, dim)
        ]
        old_clusters = [
            c.pk
            for c in UnknownCluster.objects.filter(status=ClusterStatus.OPEN).only("id", "face_centroid")
            if _vector_size(c.face_centroid) not in (0, dim)
        ]
        self.stdout.write(
            f"Old-model vectors: {old_gallery.count()} identity gallery rows, {len(old_obs)} journey observations, "
            f"{len(old_people)} journey people, {len(old_clusters)} open unknown clusters."
        )
        if dry:
            self.stdout.write(self.style.WARNING("Dry run — nothing changed."))
            return

        enrolled, skipped = enroll_all_staff_faces(push_ml=False, force=True)
        self.stdout.write(f"Staff photos re-embedded: {enrolled} staff ({skipped} skipped: no photos / no face found).")

        deleted, _ = old_gallery.delete()
        PersonObservation.objects.filter(pk__in=old_obs).delete()
        JourneyPerson.objects.filter(pk__in=old_people).update(face_embedding=[])
        UnknownCluster.objects.filter(pk__in=old_clusters).delete()
        self.stdout.write(
            f"Removed {deleted} old gallery rows, {len(old_obs)} observations, {len(old_clusters)} clusters; "
            f"cleared {len(old_people)} journey face vectors (they refill from new sightings)."
        )

        invalidate_gallery()
        try:
            result = push_face_embeddings_to_ml() or {}
        except MLServiceError as exc:
            raise CommandError(f"Re-embedded, but the gallery push to ML failed: {exc}") from exc
        self.stdout.write(
            self.style.SUCCESS(
                f"Gallery pushed to ML: {result.get('db_embeddings', '?')} vectors, "
                f"{result.get('ok_count', '?')}/{result.get('total', '?')} nodes."
            )
        )
