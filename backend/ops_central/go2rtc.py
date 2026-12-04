"""go2rtc client — register RTSP streams and exchange WebRTC SDP (viewing path)."""

from __future__ import annotations

import logging
import time
from urllib.parse import quote, urljoin

import requests
from django.conf import settings

logger = logging.getLogger(__name__)


def go2rtc_configured() -> bool:
    return bool((getattr(settings, "GO2RTC_URL", "") or "").strip())


def go2rtc_base() -> str:
    return (getattr(settings, "GO2RTC_URL", "") or "").strip().rstrip("/")


def stream_name_for(server_id: int | None, stream_key: str) -> str:
    key = (stream_key or "").strip().replace("/", "_")
    if server_id is None:
        return key
    return f"s{server_id}_{key}"


def _source_variants(rtsp_url: str) -> list[str]:
    """
    H.265 NVR → H.264 for Chrome WebRTC.

    Soft libx264 first (stable SDP on these cameras). Optional GPU hardware next.
    Never use bare RTSP copy for WebRTC — Chrome rejects HEVC.
    """
    mode = (getattr(settings, "GO2RTC_VIDEO_MODE", "h264") or "h264").strip().lower()
    rtsp = (rtsp_url or "").strip()
    if not rtsp:
        return []
    if mode in ("copy", "hevc", "h265", "passthrough"):
        # Still wrap — bare HEVC breaks browser WebRTC
        return [f"ffmpeg:{rtsp}#video=h264#audio=copy"]
    soft = f"ffmpeg:{rtsp}#video=h264#audio=copy"
    hw = f"ffmpeg:{rtsp}#video=h264#hardware#audio=copy"
    if mode in ("h264_hw", "hardware", "gpu"):
        return [hw, soft]
    if mode in ("h264_soft", "soft", "cpu"):
        return [soft]
    return [soft, hw]


WARM_TOTAL_TIMEOUT_SEC = 10.0


def _list_streams(timeout: float = 4.0) -> dict | None:
    base = go2rtc_base()
    try:
        res = requests.get(f"{base}/api/streams", timeout=timeout)
        data = res.json() if res.ok else None
    except (requests.RequestException, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _stream_uses(entry, rtsp_url: str) -> bool:
    """True when an existing go2rtc stream entry was registered for this RTSP URL."""
    if not rtsp_url:
        return False
    text = repr(entry)
    return rtsp_url in text


def _put_stream(name: str, src: str, *, timeout: float = 8.0) -> bool:
    """Register (or replace the source of) a stream. Never deletes a live stream first."""
    base = go2rtc_base()
    try:
        url = f"{base}/api/streams?name={quote(name, safe='')}&src={quote(src, safe='')}"
        res = requests.put(url, timeout=max(1.0, timeout))
        if res.status_code in (200, 201, 204):
            return True
        streams = _list_streams(timeout=min(4.0, timeout))
        return bool(streams and name in streams)
    except requests.RequestException as exc:
        logger.warning("go2rtc put %s failed: %s", name, exc)
        return False


def warm_stream(name: str, *, timeout: float = 8.0) -> bool:
    """Pull one JPEG so go2rtc starts ffmpeg/RTSP before WebRTC SDP."""
    base = go2rtc_base()
    if not base or not name:
        return False
    try:
        res = requests.get(
            f"{base}/api/frame.jpeg",
            params={"src": name},
            timeout=max(1.0, timeout),
        )
        ok = res.status_code == 200 and len(res.content or b"") > 1000
        if not ok:
            logger.warning(
                "go2rtc warm_stream %s → HTTP %s bytes=%s",
                name,
                res.status_code,
                len(res.content or b""),
            )
        return ok
    except requests.RequestException as exc:
        logger.warning("go2rtc warm_stream %s failed: %s", name, exc)
        return False


def ensure_stream(name: str, rtsp_url: str, *, total_timeout: float = WARM_TOTAL_TIMEOUT_SEC) -> bool:
    """Register a stream and warm it, within ``total_timeout`` seconds overall.

    A stream that go2rtc already has for the same RTSP URL is reused as is (other
    viewers may be watching it) — it is not deleted and re-registered.
    Returns True when a frame was decoded.
    """
    base = go2rtc_base()
    variants = _source_variants(rtsp_url)
    if not base or not name or not variants:
        return False
    deadline = time.monotonic() + max(1.0, total_timeout)

    def remaining() -> float:
        return deadline - time.monotonic()

    streams = _list_streams(timeout=min(3.0, remaining())) or {}
    if name in streams and _stream_uses(streams.get(name), rtsp_url):
        return warm_stream(name, timeout=min(8.0, remaining()))

    for src in variants:
        if remaining() < 1.0:
            break
        if not _put_stream(name, src, timeout=min(5.0, remaining())):
            continue
        if remaining() < 1.0:
            break
        if warm_stream(name, timeout=min(8.0, remaining())):
            logger.info("go2rtc stream %s ready via %s", name, src.split("#", 1)[-1][:60])
            return True
        logger.warning("go2rtc stream %s warm failed for variant #%s", name, src.split("#", 1)[-1][:60])
    return False


def exchange_webrtc_sdp(name: str, offer_sdp: str) -> tuple[str | None, str]:
    """POST browser SDP offer to go2rtc; accept HTTP 200/201 with SDP body."""
    base = go2rtc_base()
    if not base:
        return None, "GO2RTC_URL is not configured."
    if not name:
        return None, "stream name required."
    if not (offer_sdp or "").strip():
        return None, "SDP offer required."

    # SDP lines end in CRLF, the last one included. Callers strip() the offer, and without the
    # final line break go2rtc's parser fails mid-line with "EOF" (HTTP 500) on every WebRTC tile.
    offer = offer_sdp.strip().replace("\r\n", "\n").replace("\n", "\r\n") + "\r\n"
    url = urljoin(base + "/", f"api/webrtc?src={quote(name)}")
    try:
        res = requests.post(
            url,
            data=offer.encode("utf-8"),
            headers={"Content-Type": "application/sdp"},
            timeout=30,
        )
        answer = (res.text or "").strip()
        if res.status_code in (200, 201) and answer.startswith("v="):
            return answer, ""
        if res.status_code in (200, 201) and "v=0" in answer:
            return answer[answer.find("v=0") :], ""
        return None, f"go2rtc WebRTC HTTP {res.status_code}: {answer[:300]}"
    except requests.RequestException as exc:
        return None, str(exc)


# ---------------------------------------------------------------- MSE (H.265 pass-through)
#
# The wall plays the NVR main stream as-is: go2rtc pulls RTSP and re-muxes it to fMP4 (no
# transcode); the browser decodes H.265 on its GPU through Media Source Extensions over a
# WebSocket. go2rtc listens on 127.0.0.1 only; the frontend server relays /go2rtc/api/ws and
# only lets a socket through with a ticket signed here (see frontend/vite.config.ts).


def mse_enabled() -> bool:
    return bool(getattr(settings, "GO2RTC_MSE_ENABLED", False)) and bool(
        (getattr(settings, "GO2RTC_TICKET_SECRET", "") or "").strip()
    )


def mse_stream_name(server_id: int | None, stream_key: str) -> str:
    # Separate name from the WebRTC (H.264 transcode) stream so the two sources never mix.
    return f"{stream_name_for(server_id, stream_key)}_main"


def ensure_passthrough_stream(name: str, rtsp_url: str) -> bool:
    """Register ``name`` with the bare RTSP URL (go2rtc native client, no ffmpeg)."""
    rtsp = (rtsp_url or "").strip()
    if not go2rtc_base() or not name or not rtsp:
        return False
    streams = _list_streams(timeout=3.0)
    if streams is None:
        return False
    entry = streams.get(name)
    if entry is not None and _stream_uses(entry, rtsp) and "ffmpeg:" not in repr(entry):
        return True
    return _put_stream(name, rtsp, timeout=5.0)


def sign_ws_ticket(name: str, *, ttl: int | None = None) -> tuple[int, str]:
    """(expiry unix time, hex HMAC-SHA256 of "<name>.<exp>") — verified by the frontend relay."""
    import hashlib
    import hmac

    secret = (getattr(settings, "GO2RTC_TICKET_SECRET", "") or "").strip()
    life = int(ttl if ttl is not None else getattr(settings, "GO2RTC_TICKET_TTL_SEC", 60))
    exp = int(time.time()) + max(10, life)
    sig = hmac.new(secret.encode(), f"{name}.{exp}".encode(), hashlib.sha256).hexdigest()
    return exp, sig


def health_ok() -> bool:
    base = go2rtc_base()
    if not base:
        return False
    try:
        res = requests.get(f"{base}/api", timeout=3)
        return res.status_code == 200
    except requests.RequestException:
        return False
