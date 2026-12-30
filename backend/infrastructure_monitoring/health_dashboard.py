"""Annex-A health board for IT Super Admin.

Live numbers come from devices, NVRs, servers, lane machines, and open tickets
already stored in CIIS. Checks that have no collector yet stay "not connected".
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.db.models import Count
from django.utils import timezone

from .models import DeviceStatus, DeviceType, InfraAlert, InfraDevice, LaneAlarm, LaneDevice
from .nvr_health import normalize_hdd_list

WARN_STATUSES = {DeviceStatus.DEGRADED, DeviceStatus.UNKNOWN, DeviceStatus.MAINTENANCE}
TERMINAL_TICKETS = ("CLOSED", "CANCELLED", "EXPIRED")


def _num(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _metric(label: str, value: str, state: str = "ok", note: str = "") -> dict[str, str]:
    return {"label": label, "value": value, "state": state, "note": note}


def _missing(label: str, note: str) -> dict[str, str]:
    return _metric(label, "Not connected", "not_connected", note)


def _count_status(devices: list[InfraDevice]) -> dict[str, int]:
    counts = {choice: 0 for choice, _label in DeviceStatus.choices}
    for device in devices:
        counts[device.status] = counts.get(device.status, 0) + 1
    return counts


def _reach_state(devices: list[InfraDevice]) -> str:
    if not devices:
        return "not_connected"
    counts = _count_status(devices)
    if counts.get(DeviceStatus.OFFLINE, 0) or counts.get(DeviceStatus.FAULT, 0):
        return "down"
    if any(counts.get(status, 0) for status in WARN_STATUSES):
        return "warning"
    return "ok"


def _panel(
    panel_id: str,
    sr: int,
    title: str,
    href: str,
    metrics: list[dict[str, str]],
) -> dict[str, Any]:
    states = [row["state"] for row in metrics]
    if not states or all(state == "not_connected" for state in states):
        status = "not_connected"
    elif "down" in states:
        status = "down"
    elif "warning" in states:
        status = "warning"
    else:
        status = "healthy"
    live = [row for row in metrics if row["state"] != "not_connected"]
    if status == "healthy":
        summary = live[0]["value"] if live else "All connected checks are healthy"
    elif status == "not_connected":
        summary = "Waiting for devices"
    else:
        problem = next((row for row in metrics if row["state"] == status or (status == "down" and row["state"] == "down")), metrics[0])
        summary = f"{problem['label']}: {problem['value']}"
    return {
        "id": panel_id,
        "sr": sr,
        "title": title,
        "status": status,
        "summary": summary,
        "href": href,
        "metrics": metrics,
    }


def _storage_pct(metrics: dict[str, Any]) -> float | None:
    capacity = _num(metrics.get("hdd_capacity_mb"))
    free = _num(metrics.get("hdd_free_mb"))
    if capacity and capacity > 0 and free is not None:
        return round(max(0.0, min(100.0, (capacity - free) / capacity * 100.0)), 1)
    values = []
    rows = metrics.get("hdd_list") if isinstance(metrics.get("hdd_list"), list) else []
    for row in rows:
        if isinstance(row, dict):
            pct = _num(row.get("usage_pct"))
            if pct is not None:
                values.append(pct)
    return max(values) if values else None


def _usage_state(percent: float | None) -> str:
    if percent is None:
        return "not_connected"
    if percent >= 85:
        return "down"
    if percent >= 70:
        return "warning"
    return "ok"


def _channel_counts(metrics: dict[str, Any]) -> dict[str, int]:
    channels = metrics.get("channels") if isinstance(metrics.get("channels"), dict) else {}
    return {
        "total": int(channels.get("total") or metrics.get("channels_total") or 0),
        "online": int(channels.get("online") or metrics.get("channels_online") or 0),
        "recording": int(channels.get("recording") or metrics.get("channels_recording") or 0),
    }


def _disk_level(metrics: dict[str, Any]) -> str:
    rows = metrics.get("hdd_list") if isinstance(metrics.get("hdd_list"), list) else []
    disks = normalize_hdd_list(rows)
    if not disks and not metrics.get("storage_ok"):
        return "not_connected"
    levels = {str(disk.get("level") or "") for disk in disks}
    if "critical" in levels:
        return "down"
    if "warning" in levels:
        return "warning"
    if disks:
        return "ok"
    return "not_connected"


def _server_disk_pct(metrics: dict[str, Any]) -> float | None:
    disks = metrics.get("disks") if isinstance(metrics.get("disks"), list) else []
    values = [_num(disk.get("percent")) for disk in disks if isinstance(disk, dict)]
    values = [value for value in values if value is not None]
    return max(values) if values else None


def _gpu_temp(metrics: dict[str, Any]) -> float | None:
    gpus = metrics.get("gpus") if isinstance(metrics.get("gpus"), list) else []
    temps = [
        _num(gpu.get("temperature_c"))
        for gpu in gpus
        if isinstance(gpu, dict) and _num(gpu.get("temperature_c")) is not None
    ]
    return max(temps) if temps else None


def _network_panel(devices: list[InfraDevice]) -> dict[str, Any]:
    network = [device for device in devices if device.device_type == DeviceType.NETWORK]
    missing = [
        _missing("CPU and memory", "Switch CPU and memory need an SNMP reader."),
        _missing("Port errors", "Port error counters are not collected yet."),
        _missing("PoE load", "PoE load is not collected yet."),
        _missing("Firewall licence", "Firewall licence status is not collected yet."),
        _missing("WeBOC path", "WeBOC reachability is not collected yet."),
    ]
    if not network:
        return _panel(
            "network",
            1,
            "Network and security",
            "/infrastructure/network-devices",
            [_missing("Devices up / down", "Add switches, routers, or firewalls first.")] + missing,
        )
    online = sum(1 for device in network if device.status == DeviceStatus.ONLINE)
    return _panel(
        "network",
        1,
        "Network and security",
        "/infrastructure/network-devices",
        [
            _metric(
                "Devices up / down",
                f"{online} / {len(network)} online",
                _reach_state(network),
            ),
            *missing,
        ],
    )


def _camera_inventory() -> tuple[int, int]:
    """Prefer the camera list CIIS already keeps. Fall back to infrastructure rows in tests."""
    try:
        from cameras.models import Camera, CameraStatus
    except Exception:
        return 0, 0
    cameras = Camera.objects.filter(is_active=True, nvr__is_active=True)
    total = cameras.count()
    if not total:
        return 0, 0
    return total, cameras.filter(status=CameraStatus.ONLINE).count()


def _surveillance_panel(devices: list[InfraDevice]) -> dict[str, Any]:
    cameras = [device for device in devices if device.device_type == DeviceType.CAMERA]
    nvrs = [device for device in devices if device.device_type == DeviceType.NVR]
    inventory_total, inventory_online = _camera_inventory()
    metrics: list[dict[str, str]] = []
    if inventory_total:
        percent = round(inventory_online / inventory_total * 100, 1)
        if inventory_online == 0:
            camera_state = "down"
        elif inventory_online < inventory_total:
            camera_state = "warning"
        else:
            camera_state = "ok"
        metrics.append(
            _metric("Cameras online", f"{inventory_online} / {inventory_total} ({percent}%)", camera_state)
        )
    elif not cameras:
        metrics.append(_missing("Cameras online", "No cameras are registered in infrastructure."))
    else:
        online = sum(1 for device in cameras if device.status == DeviceStatus.ONLINE)
        percent = round(online / len(cameras) * 100, 1)
        if online == 0:
            camera_state = "down"
        elif online < len(cameras):
            camera_state = "warning"
        else:
            camera_state = "ok"
        metrics.append(
            _metric(
                "Cameras online",
                f"{online} / {len(cameras)} ({percent}%)",
                camera_state,
            )
        )
    if not nvrs:
        metrics.append(_missing("Recording", "No NVR is registered."))
        metrics.append(_missing("Disk health", "No NVR storage is registered."))
        metrics.append(_missing("Storage used", "No NVR storage is registered."))
    else:
        recording_state = "not_connected"
        recording_bits = []
        disk_state = "not_connected"
        storage_values = []
        for nvr in nvrs:
            readings = nvr.last_metrics or {}
            channels = _channel_counts(readings)
            if channels["total"] or channels["online"] or channels["recording"]:
                if channels["online"] > 0 and channels["recording"] == 0:
                    state = "down"
                elif channels["online"] and channels["recording"] < channels["online"]:
                    state = "warning"
                else:
                    state = "ok"
                recording_state = _worse(recording_state, state)
                recording_bits.append(f"{nvr.name} {channels['recording']}/{channels['online']}")
            level = _disk_level(readings)
            disk_state = _worse(disk_state, level)
            used = _storage_pct(readings)
            if used is not None:
                storage_values.append(used)
        if recording_bits:
            metrics.append(_metric("Recording now", ", ".join(recording_bits[:4]), recording_state))
        else:
            metrics.append(
                _metric(
                    "Recording now",
                    f"{len(nvrs)} NVR registered, recording not polled yet",
                    "warning",
                )
            )
        metrics.append(
            _metric(
                "Disk health",
                "Healthy" if disk_state == "ok" else "Needs attention" if disk_state in ("warning", "down") else "Not reported",
                disk_state,
            )
        )
        if storage_values:
            used = max(storage_values)
            metrics.append(_metric("Storage used", f"{used:.1f}% fullest disk", _usage_state(used)))
        else:
            metrics.append(_missing("Storage used", "NVRs have not reported free disk space yet."))
    metrics.append(_missing("Days of recording retained", "Oldest stored recording is not read yet."))
    return _panel("surveillance", 2, "Surveillance", "/infrastructure/nvrs", metrics)


def _servers_panel(devices: list[InfraDevice]) -> dict[str, Any]:
    servers = [device for device in devices if device.device_type == DeviceType.SERVER]
    if not servers:
        return _panel(
            "servers",
            3,
            "Servers and software",
            "/infrastructure/servers",
            [
                _missing("Server hardware", "No servers are registered."),
                _missing("CPU, memory and disk", "No server readings yet."),
                _missing("GPU temperature", "No GPU readings yet."),
                _missing("CIIS service status", "A dedicated CIIS service check is not connected yet."),
                _missing("Daily backup", "Daily backup success is not shown yet."),
            ],
        )
    online = sum(1 for device in servers if device.status == DeviceStatus.ONLINE)
    cpu_values = []
    memory_values = []
    disk_values = []
    gpu_values = []
    for server in servers:
        readings = server.last_metrics or {}
        cpu = _num(readings.get("cpu_percent"))
        memory = _num(readings.get("memory_percent"))
        disk = _server_disk_pct(readings)
        gpu = _gpu_temp(readings)
        if cpu is not None:
            cpu_values.append(cpu)
        if memory is not None:
            memory_values.append(memory)
        if disk is not None:
            disk_values.append(disk)
        if gpu is not None:
            gpu_values.append(gpu)
    metrics = [
        _metric("Servers online", f"{online} / {len(servers)}", _reach_state(servers)),
    ]
    if cpu_values or memory_values or disk_values:
        parts = []
        states = []
        if cpu_values:
            parts.append(f"CPU {max(cpu_values):.0f}%")
            states.append(_usage_state(max(cpu_values)))
        if memory_values:
            parts.append(f"memory {max(memory_values):.0f}%")
            states.append(_usage_state(max(memory_values)))
        if disk_values:
            parts.append(f"disk {max(disk_values):.0f}%")
            states.append(_usage_state(max(disk_values)))
        metrics.append(_metric("CPU, memory and disk", " · ".join(parts), _worse(*states)))
    else:
        metrics.append(_missing("CPU, memory and disk", "Servers have not reported host metrics yet."))
    if gpu_values:
        hottest = max(gpu_values)
        state = "down" if hottest >= 90 else "warning" if hottest >= 80 else "ok"
        metrics.append(_metric("GPU temperature", f"{hottest:.0f}°C", state))
    else:
        metrics.append(_missing("GPU temperature", "No GPU temperature has been reported."))
    metrics.append(_missing("CIIS service status", "Host services are collected on the server page. A CIIS service list is not connected yet."))
    metrics.append(_missing("Daily backup", "Daily backup success is not shown yet."))
    return _panel("servers", 3, "Servers and software", "/infrastructure/servers", metrics)


def _access_panel() -> dict[str, Any]:
    devices = list(LaneDevice.objects.filter(is_active=True))
    if not devices:
        return _panel(
            "access",
            4,
            "Access control and screening",
            "/infrastructure/lane-devices",
            [
                _missing("Units online", "No lane machines are registered."),
                _missing("Door forced or held open", "Door events are not collected yet."),
                _missing("Failed verifications", "Failed face checks are not counted yet."),
                _missing("Metal detector weekly test", "The weekly gate test log is not connected yet."),
            ],
        )
    connected = sum(1 for device in devices if device.last_test_ok is True)
    failed = sum(1 for device in devices if device.last_test_ok is False)
    untested = sum(1 for device in devices if device.last_test_ok is None)
    state = "down" if failed else "warning" if untested else "ok"
    recent_alarm = LaneAlarm.objects.select_related("device").order_by("-alarmed_at").first()
    if recent_alarm and recent_alarm.alarmed_at >= timezone.now() - timedelta(hours=24):
        alarm_state = "warning"
        alarm_value = f"{recent_alarm.device.name}: {recent_alarm.reason}"
    elif recent_alarm:
        alarm_state = "ok"
        alarm_value = "No alarm in the last 24 hours"
    else:
        alarm_state = "ok" if any(device.role == "walkthrough" for device in devices) else "not_connected"
        alarm_value = "No stored alarm" if alarm_state == "ok" else "Not connected"
    return _panel(
        "access",
        4,
        "Access control and screening",
        "/infrastructure/lane-devices",
        [
            _metric("Units online", f"{connected} / {len(devices)} connected", state),
            _metric("Walk-through alarm", alarm_value, alarm_state),
            _missing("Door forced or held open", "Door events are not collected yet."),
            _missing("Failed verifications", "Failed face checks are not counted yet."),
            _missing("Metal detector weekly test", "The weekly gate test log is not connected yet."),
        ],
    )


def _power_panel(devices: list[InfraDevice]) -> dict[str, Any]:
    power = [device for device in devices if device.device_type in (DeviceType.UPS, DeviceType.INVERTER)]
    missing = [
        _missing("Backup time", "Battery backup minutes are not collected yet."),
        _missing("PDU and rack temperature", "PDU load and rack temperature are not collected yet."),
        _missing("Monthly battery test", "The monthly transfer test log is not connected yet."),
    ]
    if not power:
        return _panel(
            "power",
            7,
            "Power",
            "/infrastructure/power-monitoring",
            [_missing("Mains, battery and load", "No UPS or inverter is registered.")] + missing,
        )
    batteries = []
    loads = []
    grid_down = 0
    grid_known = 0
    for device in power:
        readings = device.last_metrics or {}
        battery = _num(readings.get("battery_percent"))
        load = _num(readings.get("load_kw"))
        if battery is not None:
            batteries.append(battery)
        if load is not None:
            loads.append(load)
        if readings.get("grid_available") is not None:
            grid_known += 1
            if readings.get("grid_available") in (False, 0, "0", "false", "False"):
                grid_down += 1
    parts = [f"{sum(1 for device in power if device.status == DeviceStatus.ONLINE)} / {len(power)} online"]
    state = _reach_state(power)
    if batteries:
        lowest = min(batteries)
        parts.append(f"battery {lowest:.0f}%")
        if lowest < 15:
            state = "down"
        elif lowest < 40 and state == "ok":
            state = "warning"
    if loads:
        parts.append(f"load {max(loads):.1f} kW")
    if grid_known:
        parts.append("grid down" if grid_down else "grid available")
        if grid_down and state == "ok":
            state = "warning"
    return _panel(
        "power",
        7,
        "Power",
        "/infrastructure/power-monitoring",
        [_metric("Mains, battery and load", " · ".join(parts), state), *missing],
    )


def _service_panel(devices: list[InfraDevice]) -> dict[str, Any]:
    inventory_total, inventory_online = _camera_inventory()
    others = [
        device
        for device in devices
        if device.device_type in DeviceType.values and device.device_type != DeviceType.CAMERA
    ]
    if inventory_total:
        total = inventory_total + len(others)
        online = inventory_online + sum(1 for device in others if device.status == DeviceStatus.ONLINE)
    else:
        counted = [device for device in devices if device.device_type in DeviceType.values]
        total = len(counted)
        online = sum(1 for device in counted if device.status == DeviceStatus.ONLINE)
    if not total:
        availability = _missing("Live availability", "No infrastructure devices are registered.")
    else:
        percent = round(online / total * 100, 1)
        state = "down" if percent < 80 else "warning" if percent < 95 else "ok"
        availability = _metric("Live availability", f"{percent}% online ({online} / {total})", state)
    open_alerts = InfraAlert.objects.filter(resolved=False).count()
    critical = InfraAlert.objects.filter(resolved=False, severity="critical").count()
    alert_state = "down" if critical else "warning" if open_alerts else "ok"
    alert_value = f"{open_alerts} open · {critical} critical"
    from requests_support.models import SupportTicket

    open_tickets = SupportTicket.objects.exclude(status__in=TERMINAL_TICKETS)
    priority_rows = dict(
        open_tickets.filter(priority__in=["P1", "P2"])
        .values("priority")
        .annotate(total=Count("id"))
        .values_list("priority", "total")
    )
    p1 = int(priority_rows.get("P1") or 0)
    p2 = int(priority_rows.get("P2") or 0)
    ticket_state = "down" if p1 else "warning" if p2 else "ok"
    storage_values = [_storage_pct(device.last_metrics or {}) for device in devices if device.device_type == DeviceType.NVR]
    server_values = [_server_disk_pct(device.last_metrics or {}) for device in devices if device.device_type == DeviceType.SERVER]
    capacity_values = [value for value in storage_values + server_values if value is not None]
    if capacity_values:
        fullest = max(capacity_values)
        capacity = _metric(
            "Storage and server use",
            f"{fullest:.1f}% fullest · warning 70% · critical 85%",
            _usage_state(fullest),
        )
    else:
        capacity = _missing("Storage and server use", "No storage or server disk reading yet.")
    return _panel(
        "service",
        10,
        "Service levels, expiries and capacity",
        "/infrastructure/reports",
        [
            availability,
            _metric("Open P1 / P2", f"P1 {p1} · P2 {p2}", ticket_state),
            _metric("Open alerts", alert_value, alert_state),
            capacity,
            _missing("Clause 6.3 targets", "Contract availability targets are not entered yet."),
            _missing("Licence and warranty expiry", "Expiry dates are not entered yet."),
        ],
    )


def _worse(*states: str) -> str:
    rank = {"not_connected": 0, "ok": 1, "warning": 2, "down": 3}
    known = [state for state in states if state in rank]
    if not known:
        return "not_connected"
    return max(known, key=lambda state: rank[state])


def _empty_panel(panel_id: str, sr: int, title: str, href: str, note: str) -> dict[str, Any]:
    return _panel(panel_id, sr, title, href, [_missing(title, note)])


def _sync_camera_inventory() -> None:
    """Copy cameras and NVRs into infrastructure when that list has not been synced yet."""
    if InfraDevice.objects.filter(
        is_active=True, device_type__in=[DeviceType.CAMERA, DeviceType.NVR]
    ).exists():
        return
    try:
        from cameras.models import Camera, Nvr
        from .services import sync_cameras_and_nvrs
    except Exception:
        return
    if Camera.objects.exists() or Nvr.objects.exists():
        sync_cameras_and_nvrs()


def build_health_dashboard() -> dict[str, Any]:
    _sync_camera_inventory()
    devices = list(InfraDevice.objects.filter(is_active=True))
    panels = [
        _network_panel(devices),
        _surveillance_panel(devices),
        _servers_panel(devices),
        _access_panel(),
        _empty_panel(
            "endpoints",
            5,
            "Endpoints and displays",
            "/infrastructure/device-health",
            "Seat online, WeBOC per seat, lock-down, and patch status are not connected yet.",
        ),
        _empty_panel(
            "telephony",
            6,
            "Telephony",
            "/infrastructure/device-health",
            "PBX registration and trunk status are not connected yet.",
        ),
        _power_panel(devices),
        _empty_panel(
            "building",
            8,
            "Building services",
            "/infrastructure/device-health",
            "Generator, room climate, water leak, and internet link are not connected yet.",
        ),
        _empty_panel(
            "geofence",
            9,
            "Geo-fencing",
            "/infrastructure/alerts",
            "Facility login, restricted-zone, and wireless-device checks are not connected yet.",
        ),
        _service_panel(devices),
    ]
    panels.sort(key=lambda panel: panel["sr"])
    counts = {status: 0 for status in ("healthy", "warning", "down", "not_connected")}
    for panel in panels:
        counts[panel["status"]] = counts.get(panel["status"], 0) + 1
    return {
        "generated_at": timezone.now().isoformat(),
        "title": "Integrated health-monitoring dashboard",
        "counts": counts,
        "panels": panels,
    }
