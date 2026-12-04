from django.core.management.base import BaseCommand

from recognition.models import FaceEnrollment
from recognition.services.training import TrainingError, train_enrollment


class Command(BaseCommand):
    help = "Re-train every enrolled staff face into the multi-light gallery (all photos x lighting variants)."

    def add_arguments(self, parser):
        parser.add_argument("--staff", type=int, nargs="*", help="Only these staff ids")
        parser.add_argument(
            "--from-photos",
            action="store_true",
            help="Re-check every staff member's HR photos, rebuild their attendance face and "
            "print which photos were not accepted and why (also shown on the employee page).",
        )

    def handle(self, *args, **options):
        if options.get("from_photos"):
            return self._from_photos(options.get("staff"))
        qs = FaceEnrollment.objects.filter(is_enrolled=True).select_related("staff")
        if options.get("staff"):
            qs = qs.filter(staff_id__in=options["staff"])
        ok = failed = 0
        for enrollment in qs:
            try:
                result = train_enrollment(enrollment)
            except TrainingError as exc:
                failed += 1
                self.stdout.write(self.style.WARNING(f"staff {enrollment.staff_id}: {exc}"))
                continue
            ok += 1
            self.stdout.write(
                f"staff {enrollment.staff_id} ({enrollment.staff}): "
                f"{result['images_used']} photos -> {result['embeddings_stored']} embeddings"
            )
        self.stdout.write(self.style.SUCCESS(f"Retrained {ok}, failed {failed}"))

    def _from_photos(self, staff_ids):
        from recognition.services.training import enroll_from_staff_photos
        from users.models import Staff
        from users.staff_photos import staff_photo_paths

        qs = Staff.objects.order_by("pk")
        if staff_ids:
            qs = qs.filter(pk__in=staff_ids)
        enrolled = waiting = 0
        for staff in qs.iterator():
            if not staff_photo_paths(staff):
                continue
            from recognition.services.training_status import mark_finished

            mark_finished(staff.pk)  # clear a stale "training" / "failed" badge
            try:
                result = enroll_from_staff_photos(staff, recheck=True)
            except Exception as exc:  # noqa: BLE001 - report and carry on with the next person
                self.stdout.write(self.style.ERROR(f"staff {staff.pk} ({staff.full_name}): failed: {exc}"))
                continue
            trained = bool(result.get("trained"))
            enrolled += trained
            waiting += not trained
            line = (
                f"staff {staff.pk} ({staff.full_name}): {result.get('usable_photos')} good / "
                f"{result.get('required')} needed -> {'ENROLLED' if trained else 'not enrolled'}"
            )
            self.stdout.write(self.style.SUCCESS(line) if trained else self.style.WARNING(line))
            for item in result.get("rejected") or []:
                self.stdout.write(f"    not accepted: {item}")
        self.stdout.write(self.style.SUCCESS(f"Enrolled {enrolled}, still need photos {waiting}"))
