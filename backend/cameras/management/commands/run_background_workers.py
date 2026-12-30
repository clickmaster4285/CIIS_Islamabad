"""Run camera / journey / attendance workers outside of runserver."""

from __future__ import annotations

import os
import signal
import threading

from django.conf import settings
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = (
        "Run detection, person-journey, clip requeue, and attendance workers "
        "in this process. Keep `runserver` for the UI so navigation stays fast."
    )

    def handle(self, *args, **options):
        from config.worker_throttle import apply_worker_resource_limits

        apply_worker_resource_limits()
        os.environ["TEKEYE_DETECTION_WORKER"] = "1"

        from django.db import connections

        # Worker threads must not keep idle Postgres sessions for CONN_MAX_AGE.
        settings.DATABASES["default"]["CONN_MAX_AGE"] = 0
        connections["default"].settings_dict["CONN_MAX_AGE"] = 0

        from cameras.clip_capture import requeue_pending_clips
        from cameras.detection_worker import run_worker_forever, stop_background_worker
        from logs.monitor import start_mobile_monitor_thread, stop_mobile_monitor_thread

        try:
            from cameras.locks import is_leader

            limit = int(getattr(settings, "DETECTION_CLIP_REQUEUE_LIMIT", 50))
            if is_leader("clip_requeue"):
                requeue_pending_clips(limit=max(1, limit))
            else:
                self.stdout.write("Clip requeue skipped: another process owns it.")
        except Exception as exc:
            self.stderr.write(self.style.WARNING(f"Clip requeue skipped: {exc}"))

        from person_journey.live_worker import start_live_ingest_worker

        start_live_ingest_worker()
        start_mobile_monitor_thread()

        from object_tracking.motion_clips import start_motion_clip_worker, stop_motion_clip_worker

        start_motion_clip_worker()

        from cameras.offline_monitor import start_camera_offline_monitor, stop_camera_offline_monitor

        start_camera_offline_monitor()

        from cameras.nvr_auto_sync import start_nvr_auto_sync, stop_nvr_auto_sync

        start_nvr_auto_sync()

        from infrastructure_monitoring.lane_attendance_worker import (
            start_lane_attendance_worker,
            stop_lane_attendance_worker,
        )

        start_lane_attendance_worker()

        from cameras.phone_watch import start_phone_watch, stop_phone_watch

        start_phone_watch()

        from ops_central.gpu_guard import start_gpu_guard, stop_gpu_guard

        start_gpu_guard()

        if getattr(settings, "PERSON_JOURNEY_WORKER_ENABLED", False):
            from person_journey.journey_worker import start_journey_worker_thread

            start_journey_worker_thread()

        if getattr(settings, "ATTENDANCE_CCTV_AUTOSTART", True):
            from recognition.services.autostart import schedule_autostart

            schedule_autostart(delay_seconds=1.0)

        stop = threading.Event()

        def _shutdown(signum, _frame):
            self.stdout.write(self.style.WARNING(f"Stopping background workers (signal {signum})…"))
            stop_background_worker()
            stop_mobile_monitor_thread()
            stop_motion_clip_worker()
            stop_camera_offline_monitor()
            stop_nvr_auto_sync()
            stop_lane_attendance_worker()
            stop_phone_watch()
            stop_gpu_guard()
            stop.set()

        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)

        self.stdout.write(
            self.style.SUCCESS(
                "Background workers running (detection + journey + attendance + access-control check-in + CIIS mobile monitor + motion clips "
                "+ camera offline alerts + NVR auto-sync + GPU load guard). "
                "Ctrl+C to stop."
            )
        )

        if getattr(settings, "DETECTION_WORKER_ENABLED", True):
            run_worker_forever()
        else:
            stop.wait()
