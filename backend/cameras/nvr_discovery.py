"""Discover the camera channels configured on an NVR and save them as Camera rows.

Reuses the ISAPI (Hikvision-compatible) and Dahua CGI channel probes from
infrastructure_monitoring.nvr_health. Credentials never leave the server.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable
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


def _clean_ip(value: Any) -> str:
    ip = str(value or "").strip()
    return "" if ip in ("0.0.0.0", "::") else ip


def channel_device_ips(nvr: Nvr) -> dict[int, str]:
    """{channel: camera IP} as the NVR reports it. Empty when the NVR can't be read."""
    try:
        return {ch["channel"]: _clean_ip(ch.get("ip")) for ch in discover_nvr_channels(nvr)}
    except NvrDiscoveryError as exc:
        logger.info("NVR %s camera IPs unavailable: %s", nvr.pk, exc)
        return {}


def backfill_device_ips(*, exclude_nvr_id: int | None = None) -> int:
    """Record the camera IP on saved cameras that don't have it yet (asks each such NVR once)."""
    nvr_ids = (
        Camera.objects.filter(device_ip="", nvr__is_active=True)
        .exclude(nvr_id=exclude_nvr_id)
        .values_list("nvr_id", flat=True)
        .distinct()
    )
    saved = 0
    for nvr in Nvr.objects.filter(pk__in=list(nvr_ids)):
        ips = channel_device_ips(nvr)
        for cam in Camera.objects.filter(nvr=nvr, device_ip=""):
            ip = ips.get(cam.channel, "")
            if ip:
                Camera.objects.filter(pk=cam.pk).update(device_ip=ip)
                saved += 1
    return saved


def find_camera_by_device_ip(ip: str, *, exclude_pk: int | None = None) -> Camera | None:
    """The saved camera already showing this physical camera, if any."""
    ip = _clean_ip(ip)
    if not ip:
        return None
    qs = Camera.objects.select_related("nvr").filter(device_ip=ip)
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return qs.order_by("pk").first()


def duplicate_message(ip: str, existing: Camera) -> str:
    return (
        f"Camera {ip} is already added as {existing.code or existing.stream_key} "
        f"({existing.name}, {existing.nvr.name} channel {existing.channel}). "
        "The same physical camera is not added twice."
    )


def logical_channel(channel: Any) -> int:
    """Saved channels may be Hikvision stream IDs (101 = channel 1 main stream)."""
    ch = int(channel or 0)
    return ch // 100 if ch >= 100 else ch


ChannelReader = Callable[[Nvr], "list[dict[str, Any]] | None"]


def cached_channel_reader() -> ChannelReader:
    """Reads each NVR's channels at most once (None = the NVR could not be read)."""
    cache: dict[int, list[dict[str, Any]] | None] = {}

    def read(nvr: Nvr) -> list[dict[str, Any]] | None:
        if nvr.pk not in cache:
            try:
                cache[nvr.pk] = discover_nvr_channels(nvr)
            except NvrDiscoveryError as exc:
                logger.info("NVR %s channels unavailable: %s", nvr.pk, exc)
                cache[nvr.pk] = None
        return cache[nvr.pk]

    return read


def _camera_moved_here(
    other: Camera,
    *,
    nvr: Nvr,
    ip: str,
    online_here: bool,
    channels_here: list[dict[str, Any]],
    read_channels: ChannelReader,
) -> bool:
    """True when the saved camera ``other`` was moved to this NVR (or to another channel on it).

    The same camera IP on two NVRs that both show it online is a backup NVR recording the
    same camera: that stays a duplicate. Moved means its old channel no longer shows this
    camera live and this NVR does.
    """
    if not online_here:
        return False
    old_ch = logical_channel(other.channel)
    if other.nvr_id == nvr.pk:
        old_rows = channels_here
    else:
        old_nvr = other.nvr
        if old_nvr is None or not old_nvr.is_active:
            return True
        old_rows = read_channels(old_nvr)
        if old_rows is None:
            return False  # old NVR unreadable: cannot tell, leave the camera where it is
    for row in old_rows:
        if row["channel"] == old_ch and _clean_ip(row.get("ip")) == ip:
            # Old channel still has this camera: moved only if it is dead there.
            return not row.get("online")
    return True


def _take_nvr_name(camera: Camera, channel: dict[str, Any]) -> bool:
    """Name the saved camera as its channel is named on the NVR. True when it changed.

    A channel without a name ("Channel N" is our own stand-in) changes nothing. Only the name is
    written: Camera.save() would restart the camera's ML and attendance work.
    """
    from city_sync.outbox import sync_update

    name = channel["name"]
    if not name or name == f"Channel {channel['channel']}" or name == camera.name:
        return False
    sync_update(Camera.objects.filter(pk=camera.pk), name=name)
    logger.info("[nvr-sync] camera %s renamed %r -> %r", camera.pk, camera.name, name)
    camera.name = name
    return True


def sync_nvr_cameras(
    nvr: Nvr,
    *,
    purposes: list[str] | None = None,
    zone: str = "",
    update_names: bool = False,
    read_channels: ChannelReader | None = None,
) -> dict[str, Any]:
    """Create a Camera for every NVR channel not already saved. Returns a summary.

    A camera that was moved to this NVR from another one (or to another channel) keeps its
    saved record, history and settings: it is re-pointed here and listed in ``moved``.
    A channel whose camera IP is still live elsewhere (e.g. a backup NVR that records the
    same cameras) is skipped and listed in ``duplicate_channels``.
    """
    read_channels = read_channels or cached_channel_reader()
    channels = read_channels(nvr)
    if channels is None:
        channels = discover_nvr_channels(nvr)  # raises the reason for the caller
    # Fetched cameras run every AI service unless the caller asks for fewer.
    purposes = Camera.normalize_purposes(
        purposes or [c.value for c in CAMERA_PURPOSE_OPTIONS]
    )
    existing = {logical_channel(c.channel): c for c in Camera.objects.filter(nvr=nvr)}

    # Older cameras were saved before IPs were recorded: fill those in first so the
    # duplicate check below sees every camera already in the system.
    for ch in channels:
        cam = existing.get(ch["channel"])
        ip = _clean_ip(ch.get("ip"))
        if cam is not None and ip and cam.device_ip != ip:
            cam.device_ip = ip
            Camera.objects.filter(pk=cam.pk).update(device_ip=ip)
    backfill_device_ips(exclude_nvr_id=nvr.pk)

    created: list[Camera] = []
    moved: list[dict[str, Any]] = []
    updated: list[int] = []
    skipped: list[int] = []
    duplicates: list[dict[str, Any]] = []
    for ch in channels:
        cam = existing.get(ch["channel"])
        if cam is not None:
            if update_names and _take_nvr_name(cam, ch):
                updated.append(ch["channel"])
            else:
                skipped.append(ch["channel"])
            continue
        ip = _clean_ip(ch.get("ip"))
        other = find_camera_by_device_ip(ip)
        if other is not None and _camera_moved_here(
            other,
            nvr=nvr,
            ip=ip,
            online_here=bool(ch.get("online")),
            channels_here=channels,
            read_channels=read_channels,
        ):
            old = f"{other.nvr.name if other.nvr else 'no NVR'} channel {other.channel}"
            if other.nvr_id == nvr.pk:
                existing.pop(logical_channel(other.channel), None)
            other.nvr = nvr
            other.channel = ch["channel"]
            other.location = nvr.site.code
            other.save(update_fields=["nvr", "channel", "location", "updated_at"])
            existing[ch["channel"]] = other
            if update_names and _take_nvr_name(other, ch):
                updated.append(ch["channel"])
            moved.append(
                {"camera_id": other.pk, "channel": ch["channel"], "ip": ip, "from": old}
            )
            logger.info("[nvr-sync] camera %s moved from %s to %s channel %s", other.pk, old, nvr.name, ch["channel"])
            continue
        if other is not None:
            duplicates.append(
                {
                    "channel": ch["channel"],
                    "ip": ip,
                    "existing_camera_id": other.pk,
                    "message": duplicate_message(ip, other),
                }
            )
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
                device_ip=ip,
                status=CameraStatus.ONLINE if ch["online"] else CameraStatus.OFFLINE,
            )
        )

    return {
        "discovered": channels,
        "created": created,
        "moved": moved,
        "updated_channels": updated,
        "skipped_channels": skipped,
        "duplicate_channels": duplicates,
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
