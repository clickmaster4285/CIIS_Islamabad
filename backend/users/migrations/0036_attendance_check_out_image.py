"""Separate check-in and check-out proof photos.

Before this, one ``image`` field held both: the first camera check-out replaced the
check-in photo. Existing rows whose photo is a check-out photo get it moved to
``check_out_image``; the check-in photo is restored from that day's first
check-in detection snapshot when one still exists (copied, so snapshot cleanup
cannot break it).
"""

import logging
import os
from datetime import datetime, time, timedelta

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import migrations, models
from django.utils import timezone

logger = logging.getLogger(__name__)


def _day_bounds(day):
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(day, time.min), tz) if settings.USE_TZ else datetime.combine(day, time.min)
    return start, start + timedelta(days=1)


def _restore_check_in_photo(Snapshot, att):
    if not att.staff_id or not att.check_in:
        return None
    start, end = _day_bounds(att.date)
    snap = (
        Snapshot.objects.filter(staff_id=att.staff_id, attendance_action="check_in", detected_at__gte=start, detected_at__lt=end)
        .exclude(image="")
        .order_by("detected_at")
        .first()
    )
    if snap is None:
        return None
    try:
        with default_storage.open(snap.image.name, "rb") as fh:
            data = fh.read()
    except Exception:
        return None
    name = f"attendance/staff{att.staff_id}_check_in_{att.date:%Y%m%d}_restored{os.path.splitext(snap.image.name)[1] or '.jpg'}"
    return default_storage.save(name, ContentFile(data))


def split_photos(apps, schema_editor):
    Attendance = apps.get_model("users", "Attendance")
    Snapshot = apps.get_model("recognition", "DetectionSnapshot")
    moved = restored = 0
    for att in Attendance.objects.filter(image__contains="_check_out").iterator():
        att.check_out_image = att.image.name
        att.image = None
        moved += 1
        try:
            name = _restore_check_in_photo(Snapshot, att)
        except Exception:
            logger.exception("Could not restore check-in photo for attendance %s", att.pk)
            name = None
        if name:
            att.image = name
            restored += 1
        att.save(update_fields=["image", "check_out_image"])
    if moved:
        logger.info("Attendance photos: %s check-out photos moved, %s check-in photos restored", moved, restored)


def merge_photos(apps, schema_editor):
    Attendance = apps.get_model("users", "Attendance")
    for att in Attendance.objects.exclude(check_out_image="").exclude(check_out_image__isnull=True).iterator():
        if not att.image:
            att.image = att.check_out_image.name
            att.save(update_fields=["image"])


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0035_islamabad_head_office"),
        ("recognition", "0003_face_samples"),
    ]

    operations = [
        migrations.AddField(
            model_name="attendance",
            name="check_out_image",
            field=models.ImageField(blank=True, null=True, upload_to="attendance/"),
        ),
        migrations.RunPython(split_photos, merge_photos),
    ]
