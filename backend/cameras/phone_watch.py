"""Look at every phone-detection camera each second, so a phone is announced at once.

The detection worker visits one camera at a time and needs minutes for all of them. This only reads
what the ML nodes have already found (one status call per node, then only cameras with something on
them) and raises the same alert through maybe_emit_phone_alerts.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import requests
from django.conf import settings

from config.db import release_db

logger = logging.getLogger(__name__)

_CAMERAS_REFRESH_SEC = 30
_TIMEOUT = (2, 4)
_thread: threading.Thread | None = None
_stop = threading.Event()


def _phone_cameras() -> dict[str, dict[str, object]]:
    """ML node address -> {stream key: camera}."""
    from ml.client import require_camera_ml_url

    from .models import Camera, CameraPurpose

    nodes: dict[str, dict[str, object]] = defaultdict(dict)
    rows = Camera.objects.select_related("nvr", "nvr__site", "ml_server").filter(
        is_active=True, nvr__is_active=True, nvr__site__is_active=True, ml_server__isnull=False
    )
    for camera in rows:
        if not camera.has_purpose(CameraPurpose.PHONE_DETECTION):
            continue
        try:
            nodes[require_camera_ml_url(camera).rstrip("/")][camera.stream_key] = camera
        except Exception:
            logger.debug("Camera %s has no usable ML node", camera.pk)
    return nodes


class PhoneWatch:
    def __init__(self):
        from ml.client import ml_auth_headers

        self.session = requests.Session()
        self.session.headers.update(ml_auth_headers())
        self.session.mount("http://", requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16))
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="phone-watch")
        self.busy: set[int] = set()  # cameras that had something on them last time

    def _get(self, url: str) -> dict:
        response = self.session.get(url, timeout=_TIMEOUT)
        response.raise_for_status()
        return response.json()

    def _node(self, base: str) -> dict[str, int] | None:
        try:
            return {c["key"]: int(c.get("detections") or 0) for c in self._get(base + "/live/status").get("cameras") or []}
        except (requests.RequestException, ValueError, KeyError, TypeError):
            return None

    def _camera(self, item) -> tuple[object, list | None]:
        base, key, camera = item
        try:
            return camera, self._get(f"{base}/live/cam/{key}/detections").get("detections") or []
        except (requests.RequestException, ValueError):
            return camera, None

    def sweep(self, nodes: dict[str, dict[str, object]]) -> int:
        from .detection_utils import filter_detections_for_camera, maybe_emit_phone_alerts

        ask = []
        results: list[tuple[object, list | None]] = []
        for (base, cameras), counts in zip(nodes.items(), self.pool.map(self._node, list(nodes))):
            if counts is None:
                continue  # node not reachable: that says nothing about the phones on it
            for key, camera in cameras.items():
                if counts.get(key):
                    ask.append((base, key, camera))
                elif camera.pk in self.busy:
                    results.append((camera, []))
        results += self.pool.map(self._camera, ask)
        raised = 0
        for camera, detections in results:
            if detections is None:
                continue
            (self.busy.add if detections else self.busy.discard)(camera.pk)
            raised += maybe_emit_phone_alerts(camera, filter_detections_for_camera(camera, detections))
        return raised


def _loop() -> None:
    interval = max(0.5, float(getattr(settings, "PHONE_WATCH_INTERVAL_SEC", 1.0)))
    watch = PhoneWatch()
    nodes: dict = {}
    refreshed = 0.0
    while not _stop.is_set():
        started = time.monotonic()
        try:
            if not nodes or started - refreshed > _CAMERAS_REFRESH_SEC:
                nodes = _phone_cameras()
                refreshed = started
                release_db()
            if watch.sweep(nodes):
                release_db()
        except Exception:
            logger.exception("Phone watch failed")
            release_db()
            _stop.wait(5)
        _stop.wait(max(0.1, interval - (time.monotonic() - started)))


def start_phone_watch() -> bool:
    global _thread
    from .locks import is_leader

    if not getattr(settings, "PHONE_WATCH_ENABLED", True) or not is_leader("phone_watch"):
        return False
    if _thread and _thread.is_alive():
        return True
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="phone-watch", daemon=True)
    _thread.start()
    logger.info("Phone watch started")
    return True


def stop_phone_watch() -> None:
    _stop.set()
