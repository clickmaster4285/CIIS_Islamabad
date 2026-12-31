"""Watch each face reader without a pause, so a scan is announced at once.

The full read in lane_attendance_worker (every 25 s, two days back) stays as the safety net. Here one
small request asks only for what came after the last event seen; the readers answer in well under 0.1 s.
"""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import timedelta

import requests
from django.utils import timezone

from config.db import release_db

from .lane_devices import _auth, device_base_urls, record_lane_log, save_new_scans
from .models import LaneDevice, LaneRole

logger = logging.getLogger(__name__)

_INTERVAL_SEC = 0.4
_RETRY_SEC = 3
_RECHECK_SEC = 30
_LOST_AFTER_SEC = 10  # shorter breaks are not written to the log
_TIMEOUT = (4, 8)
_threads: dict[int, threading.Thread] = {}


class ReaderRefused(Exception):
    """Wrong username or password: do not keep trying, the reader would lock the account."""


def watched_devices():
    return LaneDevice.objects.filter(
        is_active=True,
        last_test_ok=True,
        ip_address__isnull=False,
        role__in=[LaneRole.FACE_ENTRY, LaneRole.TURNSTILE_FACE],
    )


class ReaderWatch:
    def __init__(self, device: LaneDevice):
        self.device = device
        self.base = device_base_urls(device)[0]
        self.session = requests.Session()
        self.session.verify = False
        # Times are the reader's own, exactly as it writes them: its clock may be wrong.
        self.since = (timezone.localtime() - timedelta(hours=3)).isoformat(timespec="seconds")
        self.seen: set[str] = set()

    def new_rows(self) -> list[dict]:
        end = (timezone.localtime() + timedelta(hours=6)).isoformat(timespec="seconds")
        search = uuid.uuid4().hex
        rows: list[dict] = []
        for _page in range(20):
            response = self.session.post(
                self.base + "/ISAPI/AccessControl/AcsEvent?format=json",
                json={
                    "AcsEventCond": {
                        "searchID": search,
                        "searchResultPosition": len(rows),
                        "maxResults": 30,
                        "major": 5,
                        "minor": 0,
                        "picEnable": True,
                        "startTime": self.since,
                        "endTime": end,
                    }
                },
                auth=_auth(self.device),  # a new login each time: the readers drop one after about 7 requests
                timeout=_TIMEOUT,
                allow_redirects=False,
            )
            if response.status_code == 401:
                raise ReaderRefused
            response.raise_for_status()
            body = response.json().get("AcsEvent") or {}
            page = body.get("InfoList") or []
            rows += [page] if isinstance(page, dict) else page
            if body.get("responseStatusStrg") != "MORE" or not page:
                break
        return [row for row in rows if self._key(row) not in self.seen]

    @staticmethod
    def _key(row: dict) -> str:
        return f"{row.get('serialNo')}|{row.get('time')}"

    def step(self) -> int:
        rows = self.new_rows()
        if not rows:
            return 0
        save_new_scans(self.device, self.base, rows)
        # Only after saving: when that fails, the same rows are read again.
        newest = max((str(row.get("time") or "") for row in rows), default="")
        if newest > self.since or not self.seen:
            self.since = newest or self.since
        self.seen = {self._key(row) for row in rows} | (self.seen if len(self.seen) < 2000 else set())
        return len(rows)


def _watch(device_pk: int, stop: threading.Event) -> None:
    import time

    answered = time.monotonic()
    lost = False

    while not stop.is_set():
        try:
            device = watched_devices().filter(pk=device_pk).first()
            release_db()
            if device is None:
                return
            watch = ReaderWatch(device)
            until = time.monotonic() + _RECHECK_SEC
            while not stop.is_set():
                if watch.step():
                    release_db()
                if lost:
                    away = round(time.monotonic() - answered)
                    record_lane_log(device, f"Connection is back after {away // 60} min {away % 60} s.")
                    release_db()
                    lost = False
                answered = time.monotonic()
                if time.monotonic() > until:
                    current = watched_devices().filter(pk=device_pk).first()
                    release_db()
                    if current is None:
                        return
                    if current.updated_at != device.updated_at:
                        break  # address, password or use was changed
                    until = time.monotonic() + _RECHECK_SEC
                stop.wait(_INTERVAL_SEC)
        except ReaderRefused:
            logger.warning("Reader %s refused the username or password", device_pk)
            stop.wait(60)
        except (requests.RequestException, ValueError):
            # Offline: the readers drop off the network now and then. Their log shows when.
            if not lost and time.monotonic() - answered > _LOST_AFTER_SEC:
                lost = True
                record_lane_log(device, "Connection lost: the machine does not answer on the network.", level="error")
            stop.wait(_RETRY_SEC)
        except Exception:
            logger.exception("Reader watch failed for %s", device_pk)
            stop.wait(_RETRY_SEC)
        finally:
            release_db()


def ensure_watchers(stop: threading.Event) -> None:
    """One thread per reader. Called on every full read, so new readers join by themselves."""
    for pk in watched_devices().values_list("pk", flat=True):
        thread = _threads.get(pk)
        if thread is None or not thread.is_alive():
            _threads[pk] = threading.Thread(target=_watch, args=(pk, stop), name=f"reader-{pk}", daemon=True)
            _threads[pk].start()
