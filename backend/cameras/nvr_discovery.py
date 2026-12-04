"""Discover the camera channels configured on an NVR and save them as Camera rows.

Reuses the ISAPI (Hikvision-compatible) and Dahua CGI channel probes from
infrastructure_monitoring.nvr_health. Credentials never leave the server.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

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


# ---------------------------------------------------------------------------------------------
# Push a camera name back to the NVR (channel title / OSD name)
# ---------------------------------------------------------------------------------------------

NVR_RENAME_TIMEOUT_SEC = 6.0
_AUTH_FAILED = "NVR rejected the username/password saved for it"


def _auth_failed(code, body, exc) -> bool:
    """``_http_request_ex`` answers (None, "401 unauthorized", None) when digest login fails."""
    return exc is None and (code in (401, 403) or (code is None and "401" in (body or "")))
_NAME_TAG = re.compile(r"(<name>)(.*?)(</name>)", re.S | re.I)


def _hikvision_rename(ip: str, *, username: str, password: str, port: int, channel: int, name: str):
    """ISAPI: GET the channel XML, replace <name>, PUT it back. Returns (ok, message, reachable)."""
    from infrastructure_monitoring.nvr_health import _http_request_ex

    # IP-camera (proxy) channels on NVRs first, then local video inputs (DVR / analog).
    paths = (
        f"/ISAPI/ContentMgmt/InputProxy/channels/{channel}",
        f"/ISAPI/System/Video/inputs/channels/{channel}",
    )
    kw = {"username": username, "password": password, "port": port, "timeout": NVR_RENAME_TIMEOUT_SEC}
    last = ""
    for path in paths:
        code, body, exc = _http_request_ex("GET", ip, path, **kw)
        if exc is not None:
            return False, f"NVR {ip}:{port} not reachable", False
        if _auth_failed(code, body, exc):
            return False, _AUTH_FAILED, False
        if code != 200 or not body or not _NAME_TAG.search(body):
            last = f"HTTP {code} on {path}"
            continue
        new_body = _NAME_TAG.sub(lambda m: m.group(1) + xml_escape(name) + m.group(3), body, count=1)
        code, resp, exc = _http_request_ex("PUT", ip, path, data=new_body, **kw)
        if exc is not None:
            return False, f"NVR {ip}:{port} not reachable", False
        if code == 200:
            return True, "", True
        if _auth_failed(code, resp, exc):
            return False, "NVR refused the change (check the NVR user has configuration rights)", False
        last = f"HTTP {code} on {path}"
    return False, f"NVR did not accept the name ({last})", True


def _dahua_rename(ip: str, *, username: str, password: str, port: int, channel: int, name: str):
    """Dahua CGI: ChannelTitle[n].Name is 0-based. Returns (ok, message, reachable)."""
    from infrastructure_monitoring.nvr_health import _http_request_ex

    path = (
        "/cgi-bin/configManager.cgi?action=setConfig&"
        f"ChannelTitle[{channel - 1}].Name={quote(name, safe='')}"
    )
    code, body, exc = _http_request_ex(
        "GET", ip, path, username=username, password=password, port=port, timeout=NVR_RENAME_TIMEOUT_SEC
    )
    if exc is not None:
        return False, f"NVR {ip}:{port} not reachable", False
    if code == 200 and (body or "").strip().upper() == "OK":
        return True, "", True
    if _auth_failed(code, body, exc):
        return False, _AUTH_FAILED, False
    return False, f"NVR did not accept the name (HTTP {code})", True


def push_camera_name_to_nvr(camera: Camera) -> dict[str, Any]:
    """Rename the camera's channel on its NVR to ``camera.name``.

    Never raises: returns {"ok": bool, "message": str}. The app's saved name stays the
    source of truth when the NVR cannot be updated.
    """
    nvr = camera.nvr
    channel = int(camera.channel or 0)
    name = (camera.name or "").strip()
    if nvr is None or channel < 1 or not name:
        return {"ok": False, "message": "Camera has no NVR channel to rename."}
    ip = (nvr.ip_address or "").strip()
    if not ip:
        return {"ok": False, "message": "NVR has no IP address."}
    kw = {
        "username": (nvr.username or "").strip(),
        "password": nvr.password or "",
        "port": int(nvr.http_port or 80),
        "channel": channel,
        "name": name[:32],  # NVR channel titles are short (Hikvision 32, Dahua 31-63)
    }
    order = (
        [_dahua_rename, _hikvision_rename]
        if nvr.brand == NvrBrand.DAHUA
        else [_hikvision_rename, _dahua_rename]
    )
    message = ""
    for fn in order:
        try:
            ok, message, reachable = fn(ip, **kw)
        except Exception as exc:  # parse / unexpected device answer
            logger.debug("NVR %s rename via %s failed: %s", nvr.pk, fn.__name__, exc)
            ok, message, reachable = False, "NVR rename failed", True
        if ok:
            logger.info("Renamed NVR %s channel %s to %r", nvr.pk, channel, kw["name"])
            return {"ok": True, "message": f"Name updated on NVR {nvr.name} (channel {channel})."}
        if not reachable:
            break  # no point trying the other protocol
    return {"ok": False, "message": message or "NVR rename failed"}
