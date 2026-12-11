"""Run the GPU load guard + load balancer on its own, printing every round.

Same job that ``run_background_workers`` starts in a background thread (ops_central.gpu_guard
+ ops_central.gpu_balancer); this runs it in the foreground so its work is easy to watch.
Only one process may run it (leader lock "gpu_load_guard"): start the workers with
GPU_GUARD_ENABLED=false when you use this command (scripts/run-all.ps1 does that).

    python manage.py run_gpu_balancer            # every GPU_GUARD_CHECK_SEC (20 s)
    python manage.py run_gpu_balancer --once     # one round, then exit
"""

from __future__ import annotations

import signal
import threading
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections


class Command(BaseCommand):
    help = "Run the GPU load guard and load balancer (failover, overload moves, balancing)."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Run one round and exit.")

    def handle(self, *args, **options):
        from cameras.locks import is_leader
        from ops_central import gpu_balancer, gpu_guard
        from ops_central.models import RemoteServer

        if not is_leader("gpu_load_guard"):
            self.stderr.write(
                "Another process already runs the GPU guard/balancer (e.g. run_background_workers). "
                "Stop it, or start it with GPU_GUARD_ENABLED=false."
            )
            return

        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, lambda *_: stop.set())
            except (ValueError, OSError):
                pass

        interval = gpu_guard._check_sec()
        self.stdout.write(
            f"GPU balancer running: check every {interval:.0f}s, balancing "
            f"{'ON' if gpu_balancer.enabled() else 'OFF'} (GPU_BALANCE_ENABLED), "
            f"failover after {gpu_balancer._failover_after_sec():.0f}s, "
            f"max {gpu_balancer._max_moves()} moves/round"
        )
        while not stop.is_set():
            close_old_connections()
            try:
                self._round(RemoteServer, gpu_guard, gpu_balancer)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                self.stderr.write(f"round failed: {exc}")
            finally:
                close_old_connections()
            if options["once"]:
                break
            stop.wait(interval)

    def _round(self, RemoteServer, gpu_guard, gpu_balancer) -> None:
        servers = list(RemoteServer.objects.filter(is_active=True).order_by("id"))
        counts = gpu_balancer._counts(servers)
        stamp = time.strftime("%H:%M:%S")
        parts = []
        removed = 0
        for server in servers:
            try:
                res = gpu_guard.check_server(server)
            except Exception as exc:  # noqa: BLE001
                parts.append(f"{server.name}: check failed ({exc})")
                continue
            removed += int(res.get("removed") or 0)
            state = "DOWN" if res.get("reachable") is False else ("OVERLOADED" if res.get("reasons") else "ok")
            limit = f"/{server.max_cameras}" if server.max_cameras else ""
            parts.append(f"{server.name} {counts.get(server.pk, 0)}{limit} {state}")
        result = gpu_balancer.balance_once()
        moved = {k: v for k, v in result.items() if v}
        summary = ", ".join(f"{k} {v}" for k, v in moved.items()) or "no moves"
        if removed:
            summary += f", moved/removed for overload {removed}"
        self.stdout.write(f"[{stamp}] " + (" | ".join(parts) or "no active ML servers") + f"  ->  {summary}")
