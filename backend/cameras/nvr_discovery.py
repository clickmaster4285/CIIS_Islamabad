"""Discover the camera channels configured on an NVR and save them as Camera rows.

Reuses the ISAPI (Hikvision-compatible) and Dahua CGI channel probes from
infrastructure_monitoring.nvr_health. Credentials never leave the server.
"""

from __future__ import annotations

import logging
from typing import Any

from .models import CAMERA_PURPOSE_OPTIONS, Camera, CameraStatus, Nvr, NvrBrand

logger = logging.getLogger(__name__)

MAX_DISCOVERED_CHANNELS = 256


class NvrDiscoveryError(Exception):
    """The NVR could not be reached or reported no channels."""


def _normalize_channels(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map probe rows → [{channel:int, name, online, ip}] with 1-based logical channels."""
    out: dict[int, dict[str, Any]] = {}
    for it in items or []:
        raw = str(it.get("channel") or it.get("id") or "").strip()
        if not raw.isdigit():
            continue
        ch = int(raw)
        if ch < 1 or ch in out:
            continue
        name = str(it.get("name") or "").strip() or f"Channel {ch}"
        out[ch] = {
            "channel": ch,
            "name": name[:150],
            "online": str(it.get("status") or "").lower() == "online",
            "ip": str(it.get("code") or ""),
        }
    return [out[k] for k in sorted(out)][:MAX_DISCOVERED_CHANNELS]


def discover_nvr_channels(nvr: Nvr) -> list[dict[str, Any]]:
    """Ask the NVR which camera channels it has. Raises NvrDiscoveryError."""
    from infrastructure_monitoring.nvr_health import (
        fetch_dahua_channels,
        fetch_hikvision_channels,
    )

    ip = (nvr.ip_address or "").strip()
    if not ip:
        raise NvrDiscoveryError("NVR has no IP address.")
    kwargs = {
        "username": (nvr.username or "").strip(),
        "password": nvr.password or "",
        "http_port": int(nvr.http_port or 80),
    }

    if nvr.brand == NvrBrand.DAHUA:
        probes = [fetch_dahua_channels, fetch_hikvision_channels]
    else:
        # Hikvision, Uniview (ISAPI-compatible on most models) and generic
        probes = [fetch_hikvision_channels, fetch_dahua_channels]

    last_error = ""
    for probe in probes:
        try:
            channels = _normalize_channels(probe(ip, **kwargs))
        except Exception as exc:  # network / parse errors — try the next protocol
            last_error = str(exc)[:200]
            logger.debug("NVR %s channel probe %s failed: %s", nvr.pk, probe.__name__, exc)
            continue
        if channels:
            return channels

    msg = (
        f"Could not read camera channels from NVR {ip}:{kwargs['http_port']}. "
        "Check the IP, HTTP port, username/password and that the NVR web API (ISAPI/CGI) is enabled."
    )
    if last_error:
        msg += f" ({last_error})"
    raise NvrDiscoveryError(msg)


def sync_nvr_cameras(
    nvr: Nvr,
    *,
    purposes: list[str] | None = None,
    zone: str = "",
    update_names: bool = False,
) -> dict[str, Any]:
    """Create a Camera for every NVR channel not already saved. Returns a summary."""
    channels = discover_nvr_channels(nvr)
    # Fetched cameras run every AI service unless the caller asks for fewer.
    purposes = Camera.normalize_purposes(
        purposes or [c.value for c in CAMERA_PURPOSE_OPTIONS]
    )
    existing = {c.channel: c for c in Camera.objects.filter(nvr=nvr)}

    created: list[Camera] = []
    updated: list[int] = []
    skipped: list[int] = []
    for ch in channels:
        cam = existing.get(ch["channel"])
        if cam is not None:
            if update_names and ch["name"] and cam.name != ch["name"]:
                cam.name = ch["name"]
                cam.save(update_fields=["name", "updated_at"])
                updated.append(ch["channel"])
            else:
                skipped.append(ch["channel"])
            continue
        created.append(
            Camera.objects.create(
                nvr=nvr,
                channel=ch["channel"],
                name=ch["name"],
                zone=zone,
                purpose=purposes[0],
                purposes=purposes,
                location=nvr.site.code,
                status=CameraStatus.ONLINE if ch["online"] else CameraStatus.OFFLINE,
            )
        )

    return {
        "discovered": channels,
        "created": created,
        "updated_channels": updated,
        "skipped_channels": skipped,
    }
