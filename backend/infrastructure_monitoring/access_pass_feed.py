"""New face passes at the access controls, for the pop-ups and desktop notifications.

Mobile phones seen on camera are announced the same way.

The browser asks with the last ids it has seen. With wait=1 the answer is held back until something
new is saved, so it arrives at once; the browser then asks again. Without ids it gets only the
current ones, so opening the app never replays old passes.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta

from django.db import connection
from django.db.models import Max
from django.utils import timezone
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from users.permissions import can_view_all_staff, get_location_scope, is_global_admin, is_it_superadmin, staff_location_q

from .models import LaneDevice, LaneDeviceLog

# A reader that was offline hands over up to two days of passes at once: those are not news.
# The time of a pass comes from the reader's own clock, which can be wrong (32-34 minutes slow on
# site), so "recent" is measured against the newest pass of the same reader, not the server clock.
_OLDEST = timedelta(hours=2)
_FRESH = timedelta(minutes=15)
_LIMIT = 20
_PHONE = "phone_detected"
_WAIT_SEC = 20
_LOOK_SEC = 0.2
# Each waiting browser tab holds one of the server's threads; the rest ask every few seconds instead.
_MAX_WAITING = 30

logger = logging.getLogger(__name__)
# One person trying again and again at a reader is one alert.
_SAME_TRY = timedelta(seconds=30)


class CanSeeAccessPasses(permissions.BasePermission):
    """The people who may already see other employees' attendance."""

    def has_permission(self, request, view):
        return can_view_all_staff(request.user)


def _newest() -> tuple[int, int, int]:
    from cameras.models import DetectionEvent
    from users.models import AttendanceSighting

    return (
        AttendanceSighting.objects.aggregate(m=Max("pk"))["m"] or 0,
        LaneDeviceLog.objects.aggregate(m=Max("pk"))["m"] or 0,
        DetectionEvent.objects.filter(is_alert=True, class_name=_PHONE).aggregate(m=Max("pk"))["m"] or 0,
    )


class _Bell:
    """One thread looks for new rows while anyone is waiting, whatever the number of browsers."""

    def __init__(self):
        self._cond = threading.Condition()
        self._waiting = 0
        self._newest: tuple[int, int, int] | None = None
        self._thread: threading.Thread | None = None

    def wait_beyond(self, seen: tuple[int, int, int], seconds: float) -> bool:
        """Block until there is something after `seen` or the time is up. False when too many wait."""
        with self._cond:
            if self._waiting >= _MAX_WAITING:
                return False
            self._waiting += 1
            try:
                if self._thread is None:
                    self._newest = None
                    self._thread = threading.Thread(target=self._look, name="access-pass-bell", daemon=True)
                    self._thread.start()
                self._cond.wait_for(
                    lambda: self._newest is not None and any(n > s for n, s in zip(self._newest, seen)), seconds
                )
            finally:
                self._waiting -= 1
        return True

    def _look(self) -> None:
        while True:
            with self._cond:
                if not self._waiting:
                    self._thread = None
                    connection.close()
                    return
            try:
                newest = _newest()
            except Exception:
                logger.warning("Could not look for new passes", exc_info=True)
                connection.close()
                time.sleep(2)
                continue
            with self._cond:
                self._newest = newest
                self._cond.notify_all()
            time.sleep(_LOOK_SEC)


_bell = _Bell()


def _number(raw) -> int | None:
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return None


def pass_message(template: str, staff) -> str:
    """The reader's own wording: the first line is the title. {name} and {system} are filled in;
    a line that needs {system} is left out for someone who has none assigned."""
    system = (staff.assigned_system or "").strip()
    lines = [line.strip() for line in template.splitlines() if system or "{system}" not in line]
    return "\n".join(line.replace("{system}", system).replace("{name}", staff.full_name or "") for line in lines if line)


def _employee_passes(user, after: int) -> list[dict]:
    from users.models import Attendance, AttendanceSighting, Staff

    rows = AttendanceSighting.objects.filter(
        pk__gt=after, source=AttendanceSighting.SOURCE_ACCESS, seen_at__gte=timezone.now() - _OLDEST
    ).select_related("staff")
    scope = get_location_scope(user)
    if scope and not (is_global_admin(user) or is_it_superadmin(user)):
        rows = rows.filter(staff__in=Staff.objects.filter(staff_location_q(scope)))
    rows = list(rows.order_by("-pk")[:_LIMIT])
    records = {
        (r.staff_id, r.date): r
        for r in Attendance.objects.filter(
            is_deleted=False,
            staff_id__in={row.staff_id for row in rows},
            date__in={timezone.localtime(row.seen_at).date() for row in rows},
        )
    }
    # The fingerprint of an access scan is "access:<reader id>:...".
    wording = {str(pk): text for pk, text in LaneDevice.objects.exclude(pass_message="").values_list("pk", "pass_message")}
    out = []
    for row in rows:
        reader = (row.fingerprint or "").split(":")[1:2]
        record = records.get((row.staff_id, timezone.localtime(row.seen_at).date()))
        event = "passed"
        if record is not None and record.check_in == row.seen_at:
            event = "check_in"
        elif record is not None and record.check_out == row.seen_at:
            event = "check_out"
        out.append(
            {
                "key": f"pass-{row.pk}",
                "event": event,
                "name": row.staff.full_name,
                "employee_id": row.staff.employee_id or "",
                "place": row.place,
                "at": row.seen_at,
                "status": (record.status or "") if event == "check_in" else "",
                "image": row.image.url if row.image else "",
                "message": pass_message(wording.get(reader[0], "") if reader else "", row.staff),
            }
        )
    return out


def _unknown_passes(after: int) -> list[dict]:
    """Faces the machine refused (collect_refused_faces), and faces it let through that are not in
    Employees (apply_hikvision_face_events)."""
    rows = LaneDeviceLog.objects.filter(
        pk__gt=after, source="device", level="warning", logged_at__gte=timezone.now() - _OLDEST
    ).select_related("device")
    out = []
    last_try: dict = {}
    for row in sorted(rows.order_by("-pk")[:_LIMIT], key=lambda r: (r.logged_at, r.pk)):
        refused = '"refused": true' in row.detail
        if refused:
            before = last_try.get(row.device_id)
            last_try[row.device_id] = row.logged_at
            if before is not None and row.logged_at - before <= _SAME_TRY:
                continue
        out.append(
            {
                "key": f"log-{row.pk}",
                "event": "refused" if refused else "unknown",
                "name": "Unknown person" if refused else row.message.split(" passed at ")[0],
                "employee_id": "",
                "place": row.device.name,
                "at": row.logged_at,
                "status": "",
                "image": "",
            }
        )
    return out


def _phone_alerts(user, after: int) -> list[dict]:
    from cameras.access import camera_location_scope, detection_scope_q
    from cameras.models import DetectionEvent

    rows = (
        DetectionEvent.objects.filter(
            pk__gt=after,
            is_alert=True,
            class_name=_PHONE,
            is_deleted=False,
            camera__isnull=False,
            created_at__gte=timezone.now() - _FRESH,
        )
        .filter(detection_scope_q(camera_location_scope(user)))
        .select_related("camera")
        .distinct()
    )
    return [
        {
            "key": f"phone-{row.pk}",
            "event": "phone",
            "name": row.camera.name or row.camera.code or f"Camera {row.camera_id}",
            "employee_id": "",
            "place": (row.camera.zone or "").strip(),
            "at": row.created_at,
            "status": "",
            "image": row.clip.url if row.clip else "",
        }
        for row in rows.order_by("-pk")[:_LIMIT]
    ]


def _recent_per_reader(passes: list[dict]) -> list[dict]:
    newest: dict = {}
    for p in passes:
        newest[p["place"]] = max(p["at"], newest.get(p["place"], p["at"]))
    return sorted((p for p in passes if p["at"] >= newest[p["place"]] - _FRESH), key=lambda p: p["at"])


class AccessPassFeedView(APIView):
    """GET /api/infra/access-passes/?after_pass=<id>&after_log=<id>&after_alert=<id>&wait=1"""

    permission_classes = [CanSeeAccessPasses]

    def get(self, request):
        after_pass = _number(request.query_params.get("after_pass"))
        after_log = _number(request.query_params.get("after_log"))
        # Pages opened before phone alerts existed do not send this one and do not get them.
        after_alert = _number(request.query_params.get("after_alert"))
        live = False
        if request.query_params.get("wait") == "1" and None not in (after_pass, after_log, after_alert):
            if not connection.in_atomic_block:
                connection.close()  # do not hold a database connection while waiting
            live = _bell.wait_beyond((after_pass, after_log, after_alert), _WAIT_SEC)
        # Read before the rows: a pass saved in between is then sent next time instead of being lost.
        last_pass, last_log, last_alert = _newest()
        passes: list[dict] = []
        if after_pass is not None and after_log is not None:
            if last_pass > after_pass:
                passes += [p for p in _employee_passes(request.user, after_pass) if int(p["key"][5:]) <= last_pass]
            if last_log > after_log:
                passes += [p for p in _unknown_passes(after_log) if int(p["key"][4:]) <= last_log]
            passes = _recent_per_reader(passes)
        if after_alert is not None and last_alert > after_alert:
            passes += [p for p in _phone_alerts(request.user, after_alert) if int(p["key"][6:]) <= last_alert]
        return Response(
            {"last_pass": last_pass, "last_log": last_log, "last_alert": last_alert, "live": live, "passes": passes}
        )
