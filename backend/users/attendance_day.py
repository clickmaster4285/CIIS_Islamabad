"""One employee's day: access-control passes and camera sightings."""

from __future__ import annotations

from datetime import datetime, time, timedelta

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from .models import Attendance, AttendanceSighting, Staff

_GAP = timedelta(minutes=15)
_CAMERA_TYPES = (
    "camera_detection",
    "staff_recognized",
    "face_matched",
    "zone_entry",
    "zone_exit",
)
_OUTSIDE_WORDS = ("outside", "outdoor", "exterior", "perimeter", "parking", "street", "boundary")
_INSIDE_WORDS = ("inside", "indoor", "interior", "office", "corridor", "reception", "lobby")
_ENTRANCE_WORDS = ("entrance", "entry door", "main door")
_PREMISES_LABELS = {
    "inside": "Inside office premises",
    "outside": "Outside office premises",
    "entrance": "Office entrance",
    "exit": "Office exit",
    "unknown": "Camera premises not marked",
}


def access_fingerprint(device_pk, serial: str, when) -> str:
    """Key of one face pass on one machine: its serial number, or its time when there is none."""
    token = (serial or "").strip() or when.isoformat()
    return f"access:{device_pk}:{token}"[:80]


@transaction.atomic  # seen by the notification feed only together with its picture
def remember_access_sighting(device, staff: Staff, when, photo: bytes | None, serial: str, *, kind: str) -> str:
    """Keep each face pass and its picture. Returns created, photo, or exists."""
    token = (serial or "").strip() or when.isoformat()
    fingerprint = access_fingerprint(device.pk, serial, when)
    row, created = AttendanceSighting.objects.get_or_create(
        fingerprint=fingerprint,
        defaults={
            "staff": staff,
            "seen_at": when,
            "source": AttendanceSighting.SOURCE_ACCESS,
            "kind": kind,
            "place": (device.name or "Access control")[:120],
        },
    )
    if photo and photo.startswith(b"\xff\xd8") and not row.image:
        row.image.save(f"pass-{staff.pk}-{token}.jpg", ContentFile(photo), save=True)
        return "photo" if not created else "created"
    return "created" if created else "exists"


def _media_url(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if text.startswith("http://") or text.startswith("https://") or text.startswith("/"):
        return text
    prefix = settings.MEDIA_URL if str(settings.MEDIA_URL).endswith("/") else f"{settings.MEDIA_URL}/"
    return f"{prefix}{text.lstrip('/')}"


def _image_url(field) -> str:
    if not field:
        return ""
    try:
        return field.url or ""
    except ValueError:
        return ""


def _duration_label(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours and minutes:
        return f"{hours} h {minutes} min"
    if hours:
        return f"{hours} h"
    return f"{minutes} min"


def _day_bounds(day):
    start = timezone.make_aware(datetime.combine(day, time.min))
    end = start + timedelta(days=1)
    return start, end


def _visit_totals(moments: list) -> tuple[int, int]:
    """Time from the first sighting in a visit to the last, and the gaps between visits."""
    if not moments:
        return 0, 0
    inside = 0
    outside = 0
    cluster_start = moments[0]
    cluster_end = moments[0]
    for moment in moments[1:]:
        if moment - cluster_end > _GAP:
            inside += int((cluster_end - cluster_start).total_seconds())
            outside += int((moment - cluster_end).total_seconds())
            cluster_start = moment
        cluster_end = moment
    inside += int((cluster_end - cluster_start).total_seconds())
    return inside, outside


def _cluster_count(moments: list) -> int:
    if not moments:
        return 0
    count = 1
    previous = moments[0]
    for moment in moments[1:]:
        if moment - previous > _GAP:
            count += 1
        previous = moment
    return count


def premises_label(code: str) -> str:
    return _PREMISES_LABELS.get(code, _PREMISES_LABELS["unknown"])


def camera_place(camera) -> str:
    if camera is None:
        return "Camera"
    name = (getattr(camera, "name", "") or "").strip() or (getattr(camera, "code", "") or "").strip()
    if not name:
        name = f"Camera {camera.pk}"
    channel = getattr(camera, "channel", None)
    if channel:
        return f"{name} · Ch {channel}"
    return name


def camera_premises(camera, extra_zone: str = "") -> tuple[str, str]:
    """Inside or outside only when the camera name, zone, or passage says so."""
    parts = [extra_zone]
    if camera is not None:
        parts.extend(
            [
                getattr(camera, "zone", "") or "",
                getattr(camera, "name", "") or "",
                getattr(camera, "passage_role", "") or "",
            ]
        )
    text = " ".join(str(part) for part in parts).lower()
    outside = any(word in text for word in _OUTSIDE_WORDS)
    inside = any(word in text for word in _INSIDE_WORDS)
    if outside and not inside:
        return "outside", premises_label("outside")
    if inside and not outside:
        return "inside", premises_label("inside")
    if any(word in text for word in _ENTRANCE_WORDS):
        return "entrance", premises_label("entrance")
    return "unknown", premises_label("unknown")


def _access_premises(kind: str, use: str = "") -> tuple[str, str]:
    """Check-in and check-out stay attendance. Only a premises reader says inside or outside."""
    if use == "premises_entry":
        return "inside", premises_label("inside")
    if use == "premises_exit":
        return "outside", premises_label("outside")
    if use == "none":
        return "seen", "Picture from this access control"
    if use == "check_out" or kind == AttendanceSighting.KIND_EXIT:
        return "exit", "Check-out"
    if use == "check_in":
        return "entrance", "Check-in"
    if kind == AttendanceSighting.KIND_EXIT:
        return "exit", premises_label("exit")
    return "entrance", premises_label("entrance")


def _device_use_for_sightings(rows) -> dict[int, str]:
    ids = []
    for row in rows:
        parts = (row.fingerprint or "").split(":")
        if len(parts) >= 2 and parts[0] == "access" and parts[1].isdigit():
            ids.append(int(parts[1]))
    if not ids:
        return {}
    from infrastructure_monitoring.models import LaneDevice

    return {device.pk: device.attendance_use for device in LaneDevice.objects.filter(pk__in=ids)}


def _sighting_use(row, uses: dict[int, str]) -> str:
    parts = (row.fingerprint or "").split(":")
    if len(parts) >= 2 and parts[0] == "access" and parts[1].isdigit():
        return uses.get(int(parts[1]), "")
    return ""


def _staff_for(record: Attendance):
    if record.staff_id:
        return record.staff
    user = record.user if record.user_id else None
    if user is not None and hasattr(user, "staff_profile"):
        return user.staff_profile
    return None


def _sighting_payload(item: dict | None) -> dict | None:
    if not item:
        return None
    when = item["at"]
    return {
        "at": when.isoformat() if hasattr(when, "isoformat") else when,
        "source": item["source"],
        "camera": item["camera"],
        "image": item["image"],
        "premises": item["premises"],
        "premises_label": item["premises_label"],
    }


def _camera_rows(staff: Staff, start, end) -> list[dict]:
    from person_journey.models import JourneyEvent
    from person_journey.snapshot_utils import journey_event_snapshot_url

    events = (
        JourneyEvent.objects.filter(
            journey_person__staff_id=staff.pk,
            created_at__gte=start,
            created_at__lt=end,
            event_type__in=_CAMERA_TYPES,
        )
        .select_related("camera")
        .order_by("created_at")
    )
    rows = []
    last_key = None
    last_at = None
    for event in events:
        camera = event.camera if event.camera_id else None
        if camera is not None:
            place = camera_place(camera)
        elif event.zone:
            place = event.zone
        else:
            place = "Camera"
        image = _media_url(journey_event_snapshot_url(event))
        # Keep every picture. Skip a repeat on the same camera within two minutes when it has no new picture.
        if last_key == place and last_at and event.created_at - last_at < timedelta(minutes=2) and not image:
            continue
        kind = "exit" if event.event_type == "zone_exit" else "seen"
        if event.event_type == "zone_entry":
            kind = "entrance"
        premises, premises_text = camera_premises(camera, event.zone or "")
        rows.append(
            {
                "at": event.created_at,
                "source": "cctv",
                "kind": kind,
                "place": place,
                "image": image,
                "premises": premises,
                "premises_label": premises_text,
            }
        )
        last_key = place
        last_at = event.created_at
        if len(rows) >= 80:
            break
    return rows


def _detection_rows(staff: Staff, start, end) -> list[dict]:
    """Named CCTV detections, used when a camera saw the person."""
    from cameras.models import DetectionEvent

    name = (staff.full_name or "").strip()
    personal = (getattr(staff, "personal_number", "") or "").strip()
    if not name and not personal:
        return []
    query = DetectionEvent.objects.filter(created_at__gte=start, created_at__lt=end, is_deleted=False)
    if name and personal:
        from django.db.models import Q

        query = query.filter(Q(employee_name__iexact=name) | Q(personal_number=personal))
    elif name:
        query = query.filter(employee_name__iexact=name)
    else:
        query = query.filter(personal_number=personal)
    rows = []
    for event in query.select_related("camera").order_by("created_at"):
        camera = event.camera if event.camera_id else None
        image = ""
        if event.clip:
            try:
                image = event.clip.url or ""
            except ValueError:
                image = ""
        premises, premises_text = camera_premises(camera)
        rows.append(
            {
                "at": event.created_at,
                "source": "cctv",
                "kind": "seen",
                "place": camera_place(camera) if camera is not None else "Camera",
                "image": _media_url(image),
                "premises": premises,
                "premises_label": premises_text,
            }
        )
    return rows


def last_sighting_for_record(record: Attendance) -> dict | None:
    return last_sightings_for([record]).get(record.pk)


def last_sightings_for(records) -> dict:
    """Last sighting of each record's employee on that record's day.

    One query per source for the whole page (door scans, journey events, detections),
    not one set of queries per row.
    """
    from django.db.models import F, Q
    from django.db.models.functions import Lower, TruncDate

    from cameras.models import DetectionEvent
    from person_journey.models import JourneyEvent

    records = list(records)
    found: dict = {record.pk: None for record in records}
    wanted: dict = {}
    for record in records:
        staff = _staff_for(record)
        if staff is not None and record.date:
            wanted[record.pk] = (staff, record.date)
    if not wanted:
        return found
    staff_by_id = {staff.pk: staff for staff, _day in wanted.values()}
    days = {day for _staff, day in wanted.values()}
    start, _ = _day_bounds(min(days))
    _, end = _day_bounds(max(days))
    tz = timezone.get_current_timezone()
    latest: dict = {}

    def offer(staff_id: int, row: dict) -> None:
        # Later sources win a tie, as when every row was sorted by time.
        key = (staff_id, timezone.localdate(row["at"]))
        current = latest.get(key)
        if current is None or row["at"] >= current["at"]:
            latest[key] = row

    # Door scans: few per person per day, so all of them are read.
    access_rows = list(
        AttendanceSighting.objects.filter(staff_id__in=list(staff_by_id), seen_at__gte=start, seen_at__lt=end)
    )
    uses = _device_use_for_sightings(access_rows)
    for row in access_rows:
        premises, premises_text = _access_premises(row.kind or AttendanceSighting.KIND_ENTRANCE, _sighting_use(row, uses))
        offer(
            row.staff_id,
            {
                "at": row.seen_at,
                "source": row.source or "access",
                "camera": row.place or "Access control",
                "image": _image_url(row.image),
                "premises": premises,
                "premises_label": premises_text,
            },
        )

    # Journey events: only the latest one per employee per day.
    events = list(
        JourneyEvent.objects.filter(
            journey_person__staff_id__in=list(staff_by_id),
            created_at__gte=start,
            created_at__lt=end,
            event_type__in=_CAMERA_TYPES,
        )
        .annotate(sid=F("journey_person__staff_id"), day=TruncDate("created_at", tzinfo=tz))
        .order_by("sid", "day", "-created_at", "-id")
        .distinct("sid", "day")
        .select_related("camera")
    )
    clip_ids = [e.detection_event_id for e in events if not (e.snapshot_path or "").strip() and e.detection_event_id]
    clips: dict = {}
    if clip_ids:
        for det in DetectionEvent.objects.filter(pk__in=clip_ids).only("clip"):
            clips[det.pk] = _image_url(det.clip)
    for event in events:
        camera = event.camera if event.camera_id else None
        if camera is not None:
            place = camera_place(camera)
        elif event.zone:
            place = event.zone
        else:
            place = "Camera"
        image = (event.snapshot_path or "").strip() or clips.get(event.detection_event_id, "")
        premises, premises_text = camera_premises(camera, event.zone or "")
        offer(
            event.sid,
            {
                "at": event.created_at,
                "source": "cctv",
                "camera": place,
                "image": _media_url(image),
                "premises": premises,
                "premises_label": premises_text,
            },
        )

    # Named detections: only the latest one per name / personal number per day.
    by_name: dict = {}
    by_personal: dict = {}
    for staff in staff_by_id.values():
        name = (staff.full_name or "").strip().lower()
        personal = (getattr(staff, "personal_number", "") or "").strip()
        if name:
            by_name.setdefault(name, []).append(staff.pk)
        if personal:
            by_personal.setdefault(personal, []).append(staff.pk)
    if by_name or by_personal:
        match = Q()
        if by_name:
            match |= Q(name_lower__in=list(by_name))
        if by_personal:
            match |= Q(personal_number__in=list(by_personal))
        detections = (
            DetectionEvent.objects.filter(created_at__gte=start, created_at__lt=end, is_deleted=False)
            .annotate(name_lower=Lower("employee_name"), day=TruncDate("created_at", tzinfo=tz))
            .filter(match)
            .order_by("name_lower", "personal_number", "day", "-created_at", "-id")
            .distinct("name_lower", "personal_number", "day")
            .select_related("camera")
        )
        for event in detections:
            staff_ids = set(by_name.get(event.name_lower or "", ())) | set(by_personal.get(event.personal_number or "", ()))
            if not staff_ids:
                continue
            camera = event.camera if event.camera_id else None
            premises, premises_text = camera_premises(camera)
            row = {
                "at": event.created_at,
                "source": "cctv",
                "camera": camera_place(camera) if camera is not None else "Camera",
                "image": _media_url(_image_url(event.clip)),
                "premises": premises,
                "premises_label": premises_text,
            }
            for staff_id in staff_ids:
                offer(staff_id, row)

    for pk, (staff, day) in wanted.items():
        found[pk] = _sighting_payload(latest.get((staff.pk, day)))
    return found


def build_attendance_day(record: Attendance) -> dict:
    staff = _staff_for(record)
    start, end = _day_bounds(record.date)
    passes: list[dict] = []
    entrance_times: list = []
    if staff is not None:
        access_rows = list(AttendanceSighting.objects.filter(staff=staff, seen_at__gte=start, seen_at__lt=end))
        uses = _device_use_for_sightings(access_rows)
        for row in access_rows:
            premises, premises_text = _access_premises(row.kind or AttendanceSighting.KIND_ENTRANCE, _sighting_use(row, uses))
            passes.append(
                {
                    "at": row.seen_at,
                    "source": row.source or "access",
                    "kind": row.kind or "entrance",
                    "place": row.place or "Access control",
                    "image": _image_url(row.image),
                    "premises": premises,
                    "premises_label": premises_text,
                }
            )
            if row.source == AttendanceSighting.SOURCE_ACCESS and row.kind != AttendanceSighting.KIND_EXIT:
                entrance_times.append(row.seen_at)
        passes.extend(_camera_rows(staff, start, end))
        camera_passes = [item for item in passes if item["source"] == "cctv"]
        for item in _detection_rows(staff, start, end):
            if any(
                prior["place"] == item["place"] and abs(prior["at"] - item["at"]) < timedelta(minutes=2)
                for prior in camera_passes
            ):
                continue
            passes.append(item)
    passes.sort(key=lambda item: item["at"])
    camera_times = [item["at"] for item in passes if item["source"] == "cctv"]
    has_exit = any(item["kind"] == "exit" for item in passes)
    if not passes:
        inside_seconds, outside_seconds = 0, 0
        outside_label = "0 min"
    elif not has_exit:
        inside_seconds = int((passes[-1]["at"] - passes[0]["at"]).total_seconds())
        outside_seconds = 0
        outside_label = "No exit recorded"
    else:
        inside_seconds, outside_seconds = _visit_totals([item["at"] for item in passes])
        outside_label = _duration_label(outside_seconds)
    pictures = sum(1 for item in passes if item["image"])
    last = None
    if passes:
        latest = passes[-1]
        premises = latest.get("premises")
        premises_text = latest.get("premises_label")
        if not premises:
            if latest["source"] == "cctv":
                premises, premises_text = "unknown", premises_label("unknown")
            else:
                premises, premises_text = _access_premises(latest.get("kind") or "entrance")
        last = _sighting_payload(
            {
                "at": latest["at"],
                "source": latest["source"],
                "camera": latest["place"],
                "image": latest["image"],
                "premises": premises,
                "premises_label": premises_text,
            }
        )
    return {
        "date": record.date.isoformat(),
        "staff_name": staff.full_name if staff is not None else "",
        "check_in": record.check_in,
        "check_out": record.check_out,
        "entrance_times": _cluster_count(entrance_times),
        "camera_times": len(camera_times),
        "pictures": pictures,
        "inside_label": _duration_label(inside_seconds),
        "outside_label": outside_label,
        "last_seen": last,
        "passes": [
            {
                "at": item["at"],
                "source": item["source"],
                "kind": item["kind"],
                "place": item["place"],
                "image": item["image"],
                "premises": item.get("premises") or "",
                "premises_label": item.get("premises_label") or "",
            }
            for item in passes
        ],
    }
