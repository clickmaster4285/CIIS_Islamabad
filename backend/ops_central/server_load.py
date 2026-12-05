"""Live GPU / CPU / RAM load of every ML server (ML Servers page "Live load" panel).

Each ML node reports its own numbers at ``/live/metrics?cameras=false`` (GPU utilisation and
memory of the GPU that process runs on, host CPU / RAM, the ML process's own CPU / memory, and
camera counts). Nodes are asked in parallel with a short timeout so one dead server never
slows the page. Status uses the same limits as the GPU load guard, so "Overloaded" here means
"the guard is about to remove cameras".
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

from django.conf import settings
from django.db.models import Count, Q
from django.utils import timezone

WARN_PCT = 75.0  # amber from here; red at the guard's limit


def _num(value) -> float | None:
    try:
        return None if value is None else round(float(value), 1)
    except (TypeError, ValueError):
        return None


def _level(value: float | None, limit: float) -> str:
    if value is None:
        return "unknown"
    if value >= limit:
        return "critical"
    if value >= min(WARN_PCT, limit - 1):
        return "warning"
    return "ok"


def limits() -> dict[str, float]:
    return {
        "gpu_util_pct": float(getattr(settings, "GPU_GUARD_UTIL_PCT", 97)),
        "gpu_mem_pct": float(getattr(settings, "GPU_GUARD_MEM_PCT", 92)),
        "ram_pct": float(getattr(settings, "GPU_GUARD_HOST_RAM_PCT", 92)),
        "cpu_pct": 90.0,  # not a guard trigger: shown for capacity planning only
        "warn_pct": WARN_PCT,
    }


def server_load_row(server, data: dict[str, Any] | None, lim: dict[str, float]) -> dict[str, Any]:
    from .gpu_guard import foreign_memory_message, overload_reasons

    row: dict[str, Any] = {
        "server_id": server.pk,
        "name": server.name,
        "max_cameras": int(server.max_cameras or 0),
        "assigned_count": int(getattr(server, "assigned_count", 0) or 0),
        "pinned_count": int(getattr(server, "pinned_count", 0) or 0),
        "offloaded_count": int(getattr(server, "offloaded_count", 0) or 0),
        "reachable": data is not None,
    }
    if data is None:
        row["status"] = "unreachable"
        return row

    system = data.get("system") if isinstance(data.get("system"), dict) else {}
    gpu = system.get("gpu") if isinstance(system.get("gpu"), dict) else {}
    host = system.get("host") if isinstance(system.get("host"), dict) else {}
    summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}

    mem_used, mem_total = _num(gpu.get("mem_used_mb")), _num(gpu.get("mem_total_mb"))
    mem_pct = round(100.0 * mem_used / mem_total, 1) if mem_used is not None and mem_total else None
    ram_used, ram_total = _num(host.get("ram_used_mb")), _num(host.get("ram_total_mb"))
    cpu_count = host.get("cpu_count")
    proc_cpu = _num(host.get("process_cpu_pct"))

    row["gpu"] = {
        "available": bool(gpu),
        "util_pct": _num(gpu.get("util_pct")),
        "mem_used_mb": mem_used,
        "mem_total_mb": mem_total,
        "mem_pct": mem_pct,
        "decoder_util_pct": _num(gpu.get("decoder_util_pct")),
        "torch_allocated_mb": _num(gpu.get("torch_allocated_mb")),
        # Split of used memory: the ML service (+ its decoders) vs other programs on the GPU.
        "ml_mem_mb": _num(gpu.get("ml_mem_mb")),
        "other_mem_mb": _num(gpu.get("other_mem_mb")),
        "other_process_count": gpu.get("other_process_count"),
        "source": gpu.get("source") or "",
    }
    row["cpu"] = {
        "cpu_pct": _num(host.get("cpu_pct")),
        "cpu_count": cpu_count,
        # psutil reports process CPU as % of ONE core; show it as % of the whole machine too.
        "process_cpu_pct": proc_cpu,
        "process_cpu_machine_pct": (
            round(proc_cpu / int(cpu_count), 1) if proc_cpu is not None and cpu_count else None
        ),
        "process_rss_mb": _num(host.get("process_rss_mb")),
        "process_threads": host.get("process_threads"),
    }
    row["ram"] = {"used_mb": ram_used, "total_mb": ram_total, "pct": _num(host.get("ram_pct"))}
    row["cameras"] = {
        "total": summary.get("cameras_total"),
        "connected": summary.get("cameras_connected"),
        "receiving": summary.get("cameras_receiving"),
        "starved": summary.get("cameras_starved"),
        "total_infer_fps": _num(summary.get("total_infer_fps")),
        "gpu_model_busy_pct": _num(summary.get("gpu_model_busy_pct")),
    }
    row["levels"] = {
        "gpu_util": _level(row["gpu"]["util_pct"], lim["gpu_util_pct"]),
        "gpu_mem": _level(mem_pct, lim["gpu_mem_pct"]),
        "cpu": _level(row["cpu"]["cpu_pct"], lim["cpu_pct"]),
        "ram": _level(row["ram"]["pct"], lim["ram_pct"]),
    }
    reasons = overload_reasons(data)
    row["overload_reasons"] = reasons
    row["foreign_memory"] = foreign_memory_message(data)
    if reasons:
        row["status"] = "overloaded"
    elif any(v in ("warning", "critical") for v in row["levels"].values()):
        row["status"] = "busy"
    else:
        row["status"] = "ok"
    return row


def collect_server_loads() -> dict[str, Any]:
    from .gpu_guard import fetch_metrics
    from .models import RemoteServer

    servers = list(
        RemoteServer.objects.filter(is_active=True)
        .annotate(
            assigned_count=Count("assigned_cameras", filter=Q(assigned_cameras__is_active=True), distinct=True),
            pinned_count=Count(
                "assigned_cameras",
                filter=Q(assigned_cameras__is_active=True, assigned_cameras__gpu_pinned=True),
                distinct=True,
            ),
            offloaded_count=Count(
                "offloaded_cameras",
                filter=Q(offloaded_cameras__is_active=True, offloaded_cameras__ml_server__isnull=True),
                distinct=True,
            ),
        )
        .order_by("name")
    )
    urls = {s.pk: (s.resolved_ml_base_url() or "").strip() for s in servers}

    def _fetch(sid: int):
        url = urls.get(sid)
        return sid, (fetch_metrics(url) if url else None)

    results: dict[int, dict | None] = {}
    if servers:
        with ThreadPoolExecutor(max_workers=min(8, len(servers))) as pool:
            for sid, data in pool.map(_fetch, [s.pk for s in servers]):
                results[sid] = data

    lim = limits()
    return {
        "at": timezone.now().isoformat(),
        "limits": lim,
        "servers": [server_load_row(s, results.get(s.pk), lim) for s in servers],
    }
