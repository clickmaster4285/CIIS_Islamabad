"""Central Ops — Super Admin remote server registry and live stream proxy."""

from __future__ import annotations

from ml.client import ml_auth_headers
import json
import logging
import re
from concurrent.futures import ALL_COMPLETED, ThreadPoolExecutor, wait
from urllib.parse import quote, urljoin

import requests
from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone
from rest_framework import status, viewsets
from config.media_views import MEDIA_AUTH_COOKIE
from users.token_auth import user_for_token_key
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from users.permissions import (
    apply_remote_server_scope,
    is_it_superadmin,
    is_ops_viewer,
    ops_camera_location_scope,
)

from .cache import (
    parse_camera_id as _parse_camera_id,
    prune_server_camera_cache as _prune_server_camera_cache,
    resolve_stream_key as _resolve_stream_key,
)
from .city_control import build_city_control_board
from .client import (
    apply_detected_gpu,
    delete_remote_camera,
    fetch_ml_cameras,
    fetch_remote_cameras,
    fetch_remote_detection_events,
    mark_server_health,
    probe_health,
    probe_ml_health,
    unregister_ml_camera_remote,
)
from .models import ConnectionMode, RemoteServer, AllCitiesCameraPreference
from .permissions import IsITSuperAdminOnly, IsOpsViewer
from .serializers import QuickConnectSerializer, RemoteServerSerializer
from .go2rtc import (
    ensure_stream as _go2rtc_ensure_stream,
    exchange_webrtc_sdp as _go2rtc_exchange_sdp,
    go2rtc_configured as _go2rtc_configured,
    ensure_passthrough_stream as _go2rtc_ensure_passthrough,
    health_ok as _go2rtc_health_ok,
    mse_enabled as _go2rtc_mse_enabled,
    mse_stream_name as _go2rtc_mse_name,
    sign_ws_ticket as _go2rtc_sign_ticket,
    stream_name_for as _go2rtc_stream_name,
)
from . import stream_limits
from .utils import (
    ensure_default_remote_server,
    ensure_http_url,
    ensure_ml_url,
    resolve_remote_token,
    server_token_for,
)

logger = logging.getLogger(__name__)

# Native-resolution view streams (max_width=0) are capped to this width.
VIEW_STREAM_WIDTH_CAP = 1920
_CAM_KEY_RE = re.compile(r"^cam-(\d+)$")


# ---------------------------------------------------------------- viewer location scope


def _viewer_scope_codes(user) -> set[str] | None:
    """None = may see every location; otherwise the viewer's own location codes."""
    from detentions.access import location_codes_for

    scope = ops_camera_location_scope(user)
    if not scope:
        return None
    return location_codes_for(scope)


def _code_in_scope(user, code: str) -> bool:
    from detentions.access import location_codes_for

    allowed = _viewer_scope_codes(user)
    if allowed is None:
        return True
    return bool(location_codes_for(code) & allowed)


def _scoped_servers(user):
    return apply_remote_server_scope(RemoteServer.objects.all(), user)


def _token_key_from_request(request) -> str:
    auth = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
    if auth.lower().startswith("token "):
        return auth[6:].strip()
    key = (request.query_params.get("token") or request.GET.get("token") or "").strip()
    # <img> on the same origin sends the login cookie instead of a ?token= in the URL.
    return key or (request.COOKIES.get(MEDIA_AUTH_COOKIE) or "").strip()


def _ops_user_from_request(request):
    """Resolve an ops viewer from session/DRF auth, the login cookie, or ?token=.

    ?token= is still accepted because the frontend (lib/api.ts withUrlToken) puts the
    token in <img> URLs when the API is on another origin; same-origin pages use the cookie.
    """
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False) and is_ops_viewer(user):
        return user
    key = _token_key_from_request(request)
    if not key:
        return None
    user = user_for_token_key(key)
    if user is not None and is_ops_viewer(user):
        return user
    return None


_OPS_CAMERAS_CACHE_TTL_SEC = 120


def _cache_is_fresh(server: RemoteServer, *, refresh: bool) -> bool:
    if refresh or not server.cached_cameras:
        return False
    fetched_at = server.cameras_fetched_at
    if not fetched_at:
        return False
    age = (timezone.now() - fetched_at).total_seconds()
    return age < _OPS_CAMERAS_CACHE_TTL_SEC


def _cached_camera_matches(server: RemoteServer, cam: dict, key: str) -> bool:
    """Match a cached camera row by stream key.

    ML-mode rows carry a positional ``id`` (1, 2, 3 … from /live/status), so ``cam-{id}``
    is only a valid alias for django-mode rows, whose id is the remote Camera pk.
    """
    cam_key = (cam.get("ml_stream_key") or cam.get("code") or "").strip()
    if key == cam_key:
        return True
    if server.is_ml_mode():
        return False
    cam_id = cam.get("id")
    return bool(cam_id) and key == f"cam-{cam_id}"


def _resolve_stream_rtsp_url(server: RemoteServer, stream_key: str) -> str:
    """Resolve RTSP URL for ops stream proxy / go2rtc (server-side only — not sent to browser)."""
    key = (stream_key or "").strip()
    if not key:
        return ""
    for cam in server.cached_cameras or []:
        if not isinstance(cam, dict) or not _cached_camera_matches(server, cam, key):
            continue
        url = (cam.get("rtsp_url") or cam.get("stream_url") or "").strip()
        if url:
            return url
    # Hub DB knows NVR credentials for cameras routed to this server (cam-{pk} keys),
    # and for every camera when the server is this hub itself.
    match = _CAM_KEY_RE.match(key)
    if not match:
        return ""
    try:
        from cameras.models import Camera

        camera = (
            Camera.objects.filter(pk=int(match.group(1)), is_active=True)
            .select_related("nvr", "nvr__site")
            .first()
        )
        if camera and (camera.ml_server_id == server.pk or _is_local_hub_server(server)):
            return (camera.effective_stream_url() or "").strip()
    except Exception:  # noqa: BLE001
        logger.exception("Could not resolve RTSP URL for %s on server %s", key, server.pk)
    return ""


def _cached_camera_purposes(server: RemoteServer, stream_key: str) -> list[str]:
    for cam in server.cached_cameras or []:
        if not isinstance(cam, dict) or not _cached_camera_matches(server, cam, stream_key):
            continue
        purposes = cam.get("purposes")
        if isinstance(purposes, list):
            out = [str(p).strip() for p in purposes if str(p).strip()]
            if out:
                return out
        purpose = str(cam.get("purpose") or "").strip()
        return [purpose] if purpose else []
    return []


def _reregister_ml_camera(server: RemoteServer, ml_base: str, stream_key: str, rtsp_url: str) -> bool:
    """Re-add one camera to the ML live registry (e.g. after an ML restart emptied it)."""
    if not (ml_base and stream_key and rtsp_url):
        return False
    from ml.client import MLServiceError, ml_register_cameras_bulk_at

    purposes = _cached_camera_purposes(server, stream_key)
    entry = {"key": stream_key, "rtsp_url": rtsp_url}
    if purposes:
        entry["purpose"] = purposes[0]
        entry["purposes"] = purposes
    try:
        ml_register_cameras_bulk_at(ml_base, [entry], timeout=(5, 15))
    except MLServiceError:
        return False
    return True


def _ml_stream_upstream_candidates(
    *,
    ml_base: str,
    django_base: str,
    stream_key: str,
    kind: str,
) -> list[str]:
    """Upstream URLs for one camera. The RTSP URL (it holds NVR credentials) is never put in
    a query string: a camera missing from the ML registry is re-registered with a POST body
    (``_reregister_ml_camera``) and the stream is retried."""
    key = quote((stream_key or "").strip(), safe="")
    kind_l = (kind or "live").strip().lower()
    if kind_l in ("jpeg", "snapshot"):
        path = f"/live/cam/{key}/jpeg"
    elif kind_l in ("jpeg_raw", "raw_jpeg"):
        path = f"/live/cam/{key}/jpeg/raw"
    elif kind_l == "raw":
        path = f"/live/cam/{key}/mjpeg/raw"
    else:
        path = f"/live/cam/{key}/mjpeg"
    urls = [urljoin(ml_base.rstrip("/") + "/", path.lstrip("/"))]
    if django_base and django_base.rstrip("/") != ml_base.rstrip("/"):
        urls.append(urljoin(django_base.rstrip("/") + "/", f"ml{path}"))
    return urls


_RTSP_IN_TEXT_RE = re.compile(r"rtsps?://[^\s'\"]+", re.IGNORECASE)


def _redact(text: str) -> str:
    """Strip RTSP URLs (NVR user/password) from error text shown to users or logged."""
    return _RTSP_IN_TEXT_RE.sub("rtsp://[redacted]", text or "")


# ---------------------------------------------------------------- quick-connect preview targets
_EPHEMERAL_TARGET_TTL_SEC = 2 * 3600


def _seal_ephemeral_target(base: str, ml_base: str) -> str:
    """Signed {base, ml} so the preview proxy only opens URLs QuickConnect itself produced."""
    payload = json.dumps({"b": base or "", "m": ml_base or ""}, separators=(",", ":"))
    return _remote_token_fernet().encrypt(payload.encode()).decode()


def _open_ephemeral_target(sealed: str) -> tuple[str, str] | None:
    from cryptography.fernet import InvalidToken

    sealed = (sealed or "").strip()
    if not sealed:
        return None
    try:
        raw = _remote_token_fernet().decrypt(sealed.encode(), ttl=_EPHEMERAL_TARGET_TTL_SEC).decode()
        data = json.loads(raw)
    except (InvalidToken, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return str(data.get("b") or ""), str(data.get("m") or "")


def _norm_url(url: str) -> str:
    return (url or "").strip().rstrip("/").lower()


def _registered_server_urls() -> set[str]:
    """Base / ML URLs of every saved RemoteServer (the known ML nodes and remote hubs)."""
    urls: set[str] = set()
    for server in RemoteServer.objects.all():
        for url in (server.normalized_base_url(), server.resolved_ml_base_url(), server.ml_base_url):
            if (url or "").strip():
                urls.add(_norm_url(url))
                urls.add(_norm_url(ensure_ml_url(url)))
                urls.add(_norm_url(ensure_http_url(url)))
    urls.discard("")
    return urls


def _remote_token_fernet():
    import base64
    import hashlib

    from cryptography.fernet import Fernet
    from django.conf import settings

    digest = hashlib.sha256(f"ops-quick-connect:{settings.SECRET_KEY}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


_REMOTE_TOKEN_TTL_SEC = 12 * 3600


def _seal_remote_token(token: str) -> str:
    """Encrypt a remote server's token for a browser URL, so the URL never shows it."""
    return _remote_token_fernet().encrypt(token.encode()).decode() if token else ""


def _open_remote_token(sealed: str) -> str:
    """Token from _seal_remote_token, or "" when it was changed or is older than 12 hours."""
    from cryptography.fernet import InvalidToken

    sealed = (sealed or "").strip()
    if not sealed:
        return ""
    try:
        return _remote_token_fernet().decrypt(sealed.encode(), ttl=_REMOTE_TOKEN_TTL_SEC).decode()
    except InvalidToken:
        return ""


def _browser_camera_row(cam: dict) -> dict:
    """Copy of a camera row without the RTSP URL (it carries the NVR username and password)."""
    row = dict(cam)
    row.pop("rtsp_url", None)
    row.pop("stream_url", None)
    return row


def _attach_proxy_urls(server_id: int | None, cameras: list[dict]) -> list[dict]:
    """Rewrite stream URLs to hub proxy endpoints."""
    from django.conf import settings

    webrtc_on = (
        bool(getattr(settings, "GO2RTC_ENABLED", False))
        and _go2rtc_configured()
        and _go2rtc_health_ok()
    )
    mse_on = webrtc_on and _go2rtc_mse_enabled()
    out = []
    for cam in cameras:
        row = _browser_camera_row(cam)
        raw_key = (row.get("ml_stream_key") or "").strip()
        key = quote(raw_key, safe="")
        cam_id = row.get("id")
        if server_id is not None:
            if raw_key:
                row["ml_live_stream_url"] = (
                    f"/api/ops/servers/{server_id}/mjpeg/?stream_key={key}&kind=live"
                )
                row["raw_stream_url"] = (
                    f"/api/ops/servers/{server_id}/mjpeg/?stream_key={key}&kind=raw"
                )
                # Direct NVR viewing (1080p/4K) — not the ML 720p AI buffer
                row["view_stream_url"] = (
                    f"/api/ops/servers/{server_id}/view/?stream_key={key}"
                )
                if webrtc_on:
                    row["webrtc_stream_url"] = (
                        f"/api/ops/servers/{server_id}/webrtc/?stream_key={key}"
                    )
                if mse_on:
                    row["mse_stream_url"] = f"/api/ops/servers/{server_id}/mse/?stream_key={key}"
            elif cam_id is not None:
                row["ml_live_stream_url"] = (
                    f"/api/ops/servers/{server_id}/mjpeg/?camera_id={cam_id}&kind=live"
                )
                row["view_stream_url"] = (
                    f"/api/ops/servers/{server_id}/view/?camera_id={cam_id}"
                )
                if webrtc_on:
                    row["webrtc_stream_url"] = (
                        f"/api/ops/servers/{server_id}/webrtc/?camera_id={cam_id}"
                    )
                if mse_on:
                    row["mse_stream_url"] = f"/api/ops/servers/{server_id}/mse/?camera_id={cam_id}"
        out.append(row)
    return out


def _is_local_hub_server(server: RemoteServer) -> bool:
    ml = (server.resolved_ml_base_url() or "").lower()
    base = (server.normalized_base_url() or "").lower()
    local_hosts = ("127.0.0.1", "localhost", "::1")
    return any(host in ml or host in base for host in local_hosts)


class RemoteServerViewSet(viewsets.ModelViewSet):
    queryset = RemoteServer.objects.all()
    serializer_class = RemoteServerSerializer
    permission_classes = [IsOpsViewer]

    def get_queryset(self):
        from django.db.models import Count, Q

        qs = (
            RemoteServer.objects.select_related("site", "created_by")
            .annotate(assigned_count=Count("assigned_cameras", filter=Q(assigned_cameras__is_active=True)))
            .order_by("name")
        )
        # Collector officers / location admins outside HQ see only their location's servers.
        return apply_remote_server_scope(qs, self.request.user)

    def get_permissions(self):
        if self.action in (
            "create",
            "update",
            "partial_update",
            "destroy",
            "remove_camera",
        ):
            return [IsITSuperAdminOnly()]
        return [IsOpsViewer()]

    def list(self, request, *args, **kwargs):
        ensure_default_remote_server(request.user)
        # The saved token of "Local Server" is no longer replaced with each viewer's token.
        return super().list(request, *args, **kwargs)

    def perform_create(self, serializer):
        mode = serializer.validated_data.get("connection_mode") or ConnectionMode.ML
        token = ""
        if mode != ConnectionMode.ML:
            token = resolve_remote_token(self.request, serializer.validated_data.get("auth_token"))
        server = serializer.save(created_by=self.request.user, auth_token=token or "ml-only")
        # Persist real probe result so UI does not stay "offline" after a successful save.
        if server.is_ml_mode():
            result = probe_ml_health(server.resolved_ml_base_url())
            if result.get("ok"):
                apply_detected_gpu(
                    server,
                    result,
                    preferred_index=server.gpu_device,
                    force=not (server.gpu or "").strip(),
                )
        else:
            result = probe_health(server.normalized_base_url(), token)
        mark_server_health(server, ok=bool(result.get("ok")), error=result.get("error", ""))

    def _effective_token(self, server: RemoteServer) -> str:
        """Saved token only (a loopback "this hub" entry may use the viewer's token,
        which is not stored). The viewer's token is never sent to a remote server."""
        if server.is_ml_mode():
            return ""
        return server_token_for(server, self.request.user)

    @action(detail=True, methods=["post"], url_path="test")
    def test_connection(self, request, pk=None):
        server = self.get_object()
        gpus: list = []
        if server.is_ml_mode():
            result = probe_ml_health(server.resolved_ml_base_url())
            if result.get("ok"):
                preferred = request.data.get("gpu_device") if isinstance(request.data, dict) else None
                try:
                    preferred_idx = int(preferred) if preferred is not None and str(preferred).strip() != "" else None
                except (TypeError, ValueError):
                    preferred_idx = None
                gpus = apply_detected_gpu(
                    server,
                    result,
                    preferred_index=preferred_idx,
                    force=preferred_idx is not None,
                )
        else:
            token = self._effective_token(server)
            result = probe_health(server.normalized_base_url(), token)
        mark_server_health(server, ok=result.get("ok", False), error=result.get("error", ""))
        server.refresh_from_db()
        return Response(
            {
                **result,
                "gpus": gpus or result.get("gpus") or [],
                "server": RemoteServerSerializer(server).data,
            }
        )

    @action(detail=True, methods=["get"], url_path="cameras")
    def cameras(self, request, pk=None):
        server = self.get_object()
        if not server.is_active:
            return Response({"detail": "Server is inactive."}, status=status.HTTP_400_BAD_REQUEST)

        if server.is_ml_mode():
            result = fetch_ml_cameras(server.resolved_ml_base_url(), server_name=server.name)
        else:
            token = self._effective_token(server)
            result = fetch_remote_cameras(server.normalized_base_url(), token)

        mark_server_health(
            server,
            ok=result.get("ok", False),
            error=result.get("error", ""),
        )
        if not result.get("ok"):
            return Response(result, status=status.HTTP_502_BAD_GATEWAY)

        cameras = _attach_proxy_urls(server.pk, result.get("cameras") or [])
        server.cached_cameras = result.get("cameras") or []
        server.cameras_fetched_at = timezone.now()
        server.save(update_fields=["cached_cameras", "cameras_fetched_at", "updated_at"])
        return Response(
            {
                "ok": True,
                "server_id": server.pk,
                "server_name": server.name,
                "connection_mode": server.connection_mode,
                "source": result.get("source"),
                "cameras": cameras,
                "count": len(cameras),
            }
        )

    @action(detail=True, methods=["get"], url_path="detection-events")
    def detection_events(self, request, pk=None):
        server = self.get_object()
        if server.is_ml_mode():
            return Response(
                {
                    "ok": True,
                    "results": [],
                    "count": 0,
                    "detail": "Detection history is not available for ML-only nodes.",
                }
            )
        try:
            page = max(1, int(request.query_params.get("page", 1)))
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = min(100, max(1, int(request.query_params.get("page_size", 25))))
        except (TypeError, ValueError):
            page_size = 25
        is_alert_q = request.query_params.get("is_alert")
        is_alert = None
        if is_alert_q is not None:
            is_alert = str(is_alert_q).lower() in ("1", "true", "yes")

        token = self._effective_token(server)
        result = fetch_remote_detection_events(
            server.normalized_base_url(),
            token,
            page=page,
            page_size=page_size,
            is_alert=is_alert,
        )
        if not result.get("ok"):
            return Response(result, status=status.HTTP_502_BAD_GATEWAY)
        return Response(result)

    @action(detail=True, methods=["post"], url_path="remove-camera")
    def remove_camera(self, request, pk=None):
        """Remove a camera from this server (remote delete + hub cache prune)."""
        server = self.get_object()
        explicit_key = (request.data.get("stream_key") or request.data.get("ml_stream_key") or "").strip()
        camera_id = _parse_camera_id(request.data.get("camera_id"))
        code = (request.data.get("code") or "").strip()
        if not explicit_key and camera_id is None and not code:
            return Response(
                {"detail": "stream_key, camera_id, or code is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if server.is_ml_mode():
            # ML /live/status ids are list positions, not Camera pks: resolve the real
            # stream key from the cached row and never use the id afterwards.
            stream_key = explicit_key
            if not stream_key and camera_id is not None:
                for cam in server.cached_cameras or []:
                    if isinstance(cam, dict) and cam.get("id") == camera_id:
                        stream_key = (cam.get("ml_stream_key") or cam.get("code") or "").strip()
                        break
            if not stream_key and code:
                stream_key = code
            if not stream_key:
                return Response(
                    {"detail": "Could not resolve the camera's stream key on this ML server."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            camera_id = None  # positional — never a Camera pk
        else:
            stream_key = _resolve_stream_key(explicit_key, camera_id, code)
            if camera_id is None and _CAM_KEY_RE.match(stream_key):
                camera_id = _parse_camera_id(stream_key[4:])

        removed_remote = False
        warnings: list[str] = []

        # Local hub — delete from Django registry (signals unregister ML/journey).
        # Only a "cam-{pk}" stream key identifies a local Camera row.
        key_match = _CAM_KEY_RE.match(stream_key or "")
        if _is_local_hub_server(server) and key_match:
            from cameras.models import Camera

            local = Camera.objects.filter(pk=int(key_match.group(1))).first()
            if local:
                local.delete()
                removed_remote = True

        if not removed_remote:
            if server.is_ml_mode():
                ml_result = unregister_ml_camera_remote(server.resolved_ml_base_url(), stream_key)
                if ml_result.get("ok"):
                    removed_remote = True
                else:
                    warnings.append(ml_result.get("error") or "ML unregister failed")
            elif camera_id is not None:
                token = self._effective_token(server)
                dj_result = delete_remote_camera(server.normalized_base_url(), token, camera_id)
                if dj_result.get("ok"):
                    removed_remote = True
                else:
                    warnings.append(dj_result.get("error") or "Remote delete failed")
                ml_base = server.resolved_ml_base_url()
                if ml_base and stream_key:
                    ml_result = unregister_ml_camera_remote(ml_base, stream_key)
                    if ml_result.get("ok"):
                        removed_remote = True
                    elif not dj_result.get("ok"):
                        warnings.append(ml_result.get("error") or "ML unregister failed")

        remaining = _prune_server_camera_cache(
            server,
            stream_key=stream_key,
            camera_id=camera_id,
            code=code,
            match_ids=not server.is_ml_mode(),
        )
        return Response(
            {
                "ok": True,
                "removed_remote": removed_remote,
                "warnings": warnings,
                "remaining_count": len(remaining),
            }
        )


class AllCitiesWallLockAPIView(APIView):
    """One viewer at a time for the All Cities wall (see wall_lock.py).

    GET → who holds the wall. POST → take / renew it (``{"force": true}`` lets a super admin
    take it over). DELETE → give it up.
    """

    permission_classes = [IsOpsViewer]

    def get(self, request):
        from . import wall_lock

        return Response(wall_lock.status_for(request.user))

    def post(self, request):
        from . import wall_lock

        force = str(request.data.get("force", "")).lower() in ("1", "true", "yes")
        granted, data = wall_lock.acquire(request.user, force=force)
        return Response(data, status=status.HTTP_200_OK if granted else status.HTTP_409_CONFLICT)

    def delete(self, request):
        from . import wall_lock

        return Response(wall_lock.release(request.user))


class AllCitiesCameraSelectionAPIView(APIView):
    """Load / save the current user's All Cities camera checkbox selection."""

    permission_classes = [IsOpsViewer]

    def get(self, request):
        pref, _ = AllCitiesCameraPreference.objects.get_or_create(user=request.user)
        keys = pref.selected_camera_keys if isinstance(pref.selected_camera_keys, list) else []
        return Response({"selected_camera_keys": keys})

    def put(self, request):
        raw = request.data.get("selected_camera_keys", [])
        if not isinstance(raw, list):
            return Response(
                {"detail": "selected_camera_keys must be a list of strings."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        keys = [str(k).strip() for k in raw if str(k).strip()]
        # De-dupe while preserving order
        seen: set[str] = set()
        unique: list[str] = []
        for key in keys:
            if key in seen:
                continue
            seen.add(key)
            unique.append(key)
        pref, _ = AllCitiesCameraPreference.objects.get_or_create(user=request.user)
        pref.selected_camera_keys = unique
        pref.save(update_fields=["selected_camera_keys", "updated_at"])
        return Response({"selected_camera_keys": pref.selected_camera_keys})


class CityControlGridAPIView(APIView):
    """
    Federated City Control Grid.

    For each registered city server:
    - cameras / health from Django or ML mode
    - seizures / detentions / staff / AI from that city's Django DB (django mode)
    """

    permission_classes = [IsOpsViewer]

    CACHE_TTL_SEC = 15

    def get(self, request):
        from django.core.cache import cache

        from .city_control import build_kpis

        ensure_default_remote_server(request.user)
        key = "ops-city-control-grid:v1"
        board = cache.get(key)
        if board is None:
            board = build_city_control_board(request_user=request.user)
            cache.set(key, board, self.CACHE_TTL_SEC)  # many viewers, one build every 15s
        allowed = _viewer_scope_codes(request.user)
        if allowed is None:
            return Response(board)
        # Non-HQ officers only see their own location.
        cities = [c for c in board.get("cities") or [] if _code_in_scope(request.user, c.get("location_code") or "")]
        names = {c.get("city") for c in cities}
        server_ids = {sid for c in cities for sid in (c.get("server_ids") or [])}
        return Response(
            {
                **board,
                "cities": cities,
                "kpis": build_kpis(cities),
                "alerts": [a for a in board.get("alerts") or [] if a.get("city") in names],
                "city_count": len(cities),
                "server_count": len(server_ids),
            }
        )


class CityControlSectionAPIView(APIView):
    """GET /ops/city-control/<city_id>/<section>/?days=1|7|30|90 - one left-menu screen of a city page.

    Read from data the city synced to HQ; seizure/detention lists carry case details only.
    """

    permission_classes = [IsOpsViewer]

    def get(self, request, city_id: str, section: str):
        from django.core.cache import cache

        from .city_sections import UnknownCity, build_city_section, resolve_city

        try:
            code, _name, _is_hq = resolve_city(city_id)
        except UnknownCity:
            return Response({"detail": "City not found."}, status=404)
        if not _code_in_scope(request.user, code):
            return Response({"detail": "You can only view your own location."}, status=403)

        params = request.query_params
        import hashlib

        raw = ":".join([city_id, section] + [f"{k}={params.get(k, '')}" for k in ("days", "page", "type", "camera", "alerts", "q")])
        key = "city-section:" + hashlib.sha1(raw.encode()).hexdigest()  # search text may hold spaces
        data = cache.get(key)
        if data is not None:
            return Response(data)
        try:
            data = build_city_section(city_id, section, params)
            cache.set(key, data, 20)  # many viewers, one build every 20s
            return Response(data)
        except UnknownCity:
            return Response({"detail": "City not found."}, status=404)
        except ValueError:
            return Response({"detail": "Unknown section."}, status=404)


def _analytics_scope(request) -> str:
    """Requested location, forced to the viewer's own location for non-HQ officers."""
    from city_sync.identity import location_code as site_code

    requested = (request.query_params.get("location") or "ALL").strip().upper() or "ALL"
    scope = ops_camera_location_scope(request.user)
    if not scope:
        return requested
    if requested != "ALL" and _code_in_scope(request.user, requested):
        return requested
    from detentions.access import location_codes_for

    codes = location_codes_for(scope)
    here = site_code()
    return here if here in codes else scope.strip().upper()


class AnalyticsDashboardAPIView(APIView):
    """GET /ops/analytics/?location=ALL|CODE&from=YYYY-MM-DD&to=YYYY-MM-DD - Analytics Dashboard data."""

    permission_classes = [IsOpsViewer]

    def get(self, request):
        from django.core.cache import cache

        from .analytics import build_dashboard

        p = request.query_params
        scope, raw_from, raw_to = _analytics_scope(request), p.get("from"), p.get("to")
        key = f"ops-analytics:{scope}:{raw_from}:{raw_to}"
        data = cache.get(key)
        if data is None:
            data = build_dashboard(scope=scope, raw_from=raw_from, raw_to=raw_to)
            cache.set(key, data, 20)  # many viewers, one build every 20s
        return Response(data)


class AnalyticsEventLogAPIView(APIView):
    """GET /ops/analytics/events/?location=&from=&to=&q=&severity=High,Low&type=Person&page= - searchable log."""

    permission_classes = [IsOpsViewer]

    def get(self, request):
        from .analytics import event_log

        p = request.query_params

        def listed(name: str) -> list[str]:
            return [v.strip() for v in (p.get(name) or "").split(",") if v.strip()]

        try:
            page = int(p.get("page") or 1)
        except ValueError:
            page = 1
        return Response(
            event_log(
                scope=_analytics_scope(request),
                raw_from=p.get("from"),
                raw_to=p.get("to"),
                q=p.get("q") or "",
                severities=listed("severity"),
                types=listed("type"),
                page=page,
            )
        )


class CityCamerasAPIView(APIView):
    """
    HQ: GET /ops/city-cameras/<code>/ - a synced city's cameras and a short view pass.
    The browser then loads video straight from the city server (city_sync CityCameraStreamView),
    so watching a city's cameras puts no load on HQ.
    """

    permission_classes = [IsOpsViewer]

    def get(self, request, code: str):
        from city_sync.models import CityCamera, HqCityStatus, SyncSite
        from city_sync.view_pass import PASS_TTL_SEC, issue_pass
        from city_sync.views import city_health_state

        site = SyncSite.objects.filter(location_code=code.upper()).first()
        if site is None:
            return Response({"detail": "Location not found."}, status=status.HTTP_404_NOT_FOUND)
        if not _code_in_scope(request.user, site.location_code):
            return Response({"detail": "You can only view your own location."}, status=status.HTTP_403_FORBIDDEN)
        issued = issue_pass(site.location_code, user=getattr(request.user, "username", "") or "")
        if issued is None:
            return Response(
                {"detail": "This location has no active sync key. Create one on Locations & Sync."},
                status=status.HTTP_409_CONFLICT,
            )
        view_pass, expires_at = issued
        st = HqCityStatus.objects.filter(location_code=site.location_code).first()
        state = city_health_state(st, timezone.now())[0] if st else "UNKNOWN"
        cameras = [
            {
                "id": c.origin_pk,
                "name": c.name or c.code or f"Camera {c.origin_pk}",
                "code": c.code,
                "zone": c.zone,
                "location": c.location,
                "site_name": c.site_name,
                "channel": c.channel,
            }
            for c in CityCamera.objects.filter(location_code=site.location_code).order_by("origin_pk")
        ]
        return Response(
            {
                "location_code": site.location_code,
                "name": site.name,
                "base_url": site.base_url.rstrip("/"),
                "state": state,
                "pass": view_pass,
                "expires_at": expires_at,
                "pass_ttl_sec": PASS_TTL_SEC,
                "cameras": cameras,
            }
        )


class AllCitiesStreamsAPIView(APIView):
    """Aggregate live cameras from every active connected Central Ops server."""

    permission_classes = [IsOpsViewer]

    def get(self, request):
        ensure_default_remote_server(request.user)
        refresh = str(request.query_params.get("refresh", "")).lower() in ("1", "true", "yes")
        servers = list(_scoped_servers(request.user).filter(is_active=True).order_by("name"))
        servers_out: list[dict] = []
        cameras_out: list[dict] = []

        def fetch_server(server: RemoteServer) -> dict:
            if server.is_ml_mode():
                return fetch_ml_cameras(
                    server.resolved_ml_base_url(),
                    server_name=server.name,
                )
            token = server_token_for(server, request.user)
            if not token:
                return {"ok": False, "error": "No auth token saved for this server.", "cameras": []}
            return fetch_remote_cameras(server.normalized_base_url(), token)

        live_results: dict = {}
        # Soft load: never block on servers that already have any camera cache.
        # Only contact remotes when refresh=1 or the cache is empty (first paint).
        # TTL freshness still applies on refresh paths via _cache_is_fresh.
        servers_to_fetch = [
            server
            for server in servers
            if refresh or not (server.cached_cameras and len(server.cached_cameras) > 0)
        ]
        # Keep soft loads snappy for mobile / WAN; hard refresh gets a bit more time.
        overall_fetch_timeout = 10.0 if refresh else 6.0
        if servers_to_fetch:
            executor = ThreadPoolExecutor(max_workers=min(8, len(servers_to_fetch)))
            try:
                future_to_id = {
                    executor.submit(fetch_server, server): server.pk
                    for server in servers_to_fetch
                }
                done, not_done = wait(
                    future_to_id.keys(),
                    timeout=overall_fetch_timeout,
                    return_when=ALL_COMPLETED,
                )
                for future in done:
                    server_id = future_to_id[future]
                    try:
                        live_results[server_id] = future.result(timeout=0)
                    except Exception as exc:  # noqa: BLE001 — surface remote failures per server
                        live_results[server_id] = {
                            "ok": False,
                            "error": str(exc) or "Failed to fetch cameras",
                            "cameras": [],
                        }
                for future in not_done:
                    server_id = future_to_id[future]
                    future.cancel()
                    live_results[server_id] = {
                        "ok": False,
                        "error": "Timed out contacting ML server",
                        "cameras": [],
                    }
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

        for server in servers:
            entry: dict = {
                "id": server.pk,
                "name": server.name,
                "location_code": server.location_code or "",
                "connection_mode": server.connection_mode,
                "ml_base_url": server.resolved_ml_base_url(),
                "last_health": server.last_health or "",
                "last_error": server.last_error or "",
                "ok": False,
                "source": "",
                "error": "",
                "camera_count": 0,
            }
            raw_cameras: list = []

            # Soft load: serve any existing cache immediately (ignore TTL) so mobile
            # clients never wait on distant ML nodes when we already know the cameras.
            soft_cache_ok = (not refresh) and bool(server.cached_cameras)
            use_cache = soft_cache_ok or _cache_is_fresh(server, refresh=refresh)
            if use_cache:
                raw_cameras = list(server.cached_cameras or [])
                entry["ok"] = True
                entry["source"] = "cache"
            else:
                result = live_results.get(server.pk, {"ok": False, "error": "Failed to fetch cameras"})

                mark_server_health(
                    server,
                    ok=result.get("ok", False),
                    error=result.get("error", ""),
                )
                server.refresh_from_db()
                entry["last_health"] = server.last_health or ""
                entry["last_error"] = server.last_error or ""

                if result.get("ok"):
                    raw_cameras = list(result.get("cameras") or [])
                    server.cached_cameras = raw_cameras
                    server.cameras_fetched_at = timezone.now()
                    server.save(
                        update_fields=["cached_cameras", "cameras_fetched_at", "updated_at"]
                    )
                    entry["ok"] = True
                    entry["source"] = result.get("source") or "live"
                else:
                    entry["error"] = result.get("error") or "Failed to fetch cameras"
                    if server.cached_cameras:
                        raw_cameras = list(server.cached_cameras or [])
                        entry["source"] = "cache_fallback"
                        entry["ok"] = True
                        # Cameras are shown from cache — don't alarm the wall UI
                        entry["error"] = ""

            cameras = _attach_proxy_urls(server.pk, raw_cameras)
            for cam in cameras:
                row = dict(cam)
                row["server_id"] = server.pk
                row["server_name"] = server.name
                row["location_code"] = server.location_code or ""
                cameras_out.append(row)

            entry["camera_count"] = len(cameras)
            servers_out.append(entry)

        return Response(
            {
                "ok": True,
                "servers": servers_out,
                "cameras": cameras_out,
                "count": len(cameras_out),
                "server_count": len(servers_out),
            }
        )


class ProbeMlGpusAPIView(APIView):
    """Discover CUDA GPUs on an ML node or this Django host (IT Super Admin)."""

    permission_classes = [IsITSuperAdminOnly]

    def post(self, request):
        return self._probe(request)

    def get(self, request):
        return self._probe(request)

    def _probe(self, request):
        from .client import list_host_gpus_nvidia_smi, _is_local_ml_url
        from .utils import ensure_ml_url

        raw_url = ""
        if hasattr(request, "data") and isinstance(request.data, dict):
            raw_url = (request.data.get("ml_base_url") or request.data.get("url") or "").strip()
        if not raw_url:
            raw_url = (
                request.query_params.get("ml_base_url")
                or request.query_params.get("url")
                or ""
            ).strip()

        # No URL → list GPUs on this Django machine (nvidia-smi).
        if not raw_url:
            host_gpus = list_host_gpus_nvidia_smi()
            if not host_gpus:
                return Response(
                    {
                        "ok": False,
                        "error": "No NVIDIA GPUs found on this host (nvidia-smi empty or missing).",
                        "ml_base_url": "",
                        "gpus": [],
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )
            return Response(
                {
                    "ok": True,
                    "ml_base_url": "",
                    "gpus": host_gpus,
                    "ml_device": host_gpus[0]["index"],
                    "cuda_available": True,
                    "cuda_device_name": host_gpus[0].get("name"),
                    "cuda_device_count": len(host_gpus),
                    "source": "host_nvidia_smi",
                    "error": None,
                }
            )

        ml_base = ensure_ml_url(raw_url)
        result = probe_ml_health(ml_base)
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        gpus = list(result.get("gpus") or [])

        # Local ML: prefer full host inventory (sees all GPUs even if CUDA_VISIBLE_DEVICES pins one).
        if _is_local_ml_url(ml_base):
            host_gpus = list_host_gpus_nvidia_smi()
            if host_gpus and len(host_gpus) >= max(len(gpus), 1):
                gpus = host_gpus

        if not result.get("ok") and not gpus:
            # Last resort for any URL that points at this box by LAN IP
            host_gpus = list_host_gpus_nvidia_smi()
            if host_gpus:
                gpus = host_gpus
            else:
                return Response(
                    {
                        "ok": False,
                        "error": result.get("error") or "ML unreachable",
                        "ml_base_url": ml_base,
                        "gpus": [],
                    },
                    status=status.HTTP_502_BAD_GATEWAY,
                )

        return Response(
            {
                "ok": True if gpus else bool(result.get("ok")),
                "ml_base_url": ml_base,
                "gpus": gpus,
                "ml_device": data.get("ml_device"),
                "cuda_available": data.get("cuda_available") if data else bool(gpus),
                "cuda_device_name": data.get("cuda_device_name")
                if data
                else (gpus[0]["name"] if gpus else None),
                "cuda_device_count": data.get("cuda_device_count") if data else len(gpus),
                "source": "ml_health" if result.get("ok") else "host_nvidia_smi",
                "error": None if gpus else (result.get("error") or None),
            }
        )


class QuickConnectView(APIView):
    """Connect to an ML node (default) or remote Django; save + list that server's cameras."""

    permission_classes = [IsITSuperAdminOnly]

    def post(self, request):
        ser = QuickConnectSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        mode = ser.validated_data.get("connection_mode") or ConnectionMode.ML
        base = (ser.validated_data.get("base_url") or "").rstrip("/")
        ml_base = (ser.validated_data.get("ml_base_url") or "").strip().rstrip("/")
        name = (ser.validated_data.get("name") or "").strip() or "ML Server"
        location_code = (ser.validated_data.get("location_code") or "").strip().upper()
        do_save = bool(ser.validated_data.get("save", True))

        # ——— ML-only: cameras from this ML server only ———
        if mode == ConnectionMode.ML:
            if not ml_base:
                return Response(
                    {"ok": False, "error": "ML server URL is required."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            health = probe_ml_health(ml_base)
            if not health.get("ok"):
                return Response(
                    {
                        "ok": False,
                        "error": health.get("error") or "ML connection failed",
                        "health": health,
                    },
                    status=status.HTTP_502_BAD_GATEWAY,
                )
            cams = fetch_ml_cameras(ml_base, server_name=name)
            if not cams.get("ok"):
                return Response(cams, status=status.HTTP_502_BAD_GATEWAY)

            server_id = None
            if do_save:
                defaults = {
                    "connection_mode": ConnectionMode.ML,
                    "location_code": location_code,
                    "base_url": ml_base,
                    "ml_base_url": ml_base,
                    "auth_token": "ml-only",
                    "is_active": True,
                    "created_by": request.user,
                    "cached_cameras": cams.get("cameras") or [],
                    "cameras_fetched_at": timezone.now(),
                }
                site_id = ser.validated_data.get("site")
                if site_id is not None:
                    defaults["site_id"] = site_id
                gpu = (ser.validated_data.get("gpu") or "").strip()
                if gpu:
                    defaults["gpu"] = gpu
                gpu_device = ser.validated_data.get("gpu_device")
                if gpu_device is not None:
                    defaults["gpu_device"] = int(gpu_device)
                max_cameras = ser.validated_data.get("max_cameras")
                if max_cameras:
                    defaults["max_cameras"] = int(max_cameras)
                server, _ = RemoteServer.objects.update_or_create(
                    name=name,
                    defaults=defaults,
                )
                if health.get("ok"):
                    apply_detected_gpu(
                        server,
                        health,
                        preferred_index=server.gpu_device,
                        force=not (server.gpu or "").strip(),
                    )
                mark_server_health(server, ok=True, error="")
                server_id = server.pk
                cameras = _attach_proxy_urls(server_id, cams.get("cameras") or [])
            else:
                cameras = []
                target = quote(_seal_ephemeral_target(ml_base, ml_base), safe="")
                for cam in cams.get("cameras") or []:
                    row = _browser_camera_row(cam)
                    key = (row.get("ml_stream_key") or "").strip()
                    if key:
                        row["ml_live_stream_url"] = (
                            f"/api/ops/ephemeral-mjpeg/?base_url={quote(ml_base, safe='')}"
                            f"&ml_base_url={quote(ml_base, safe='')}"
                            f"&stream_key={quote(key, safe='')}"
                            f"&kind=live"
                            f"&target={target}"
                        )
                    cameras.append(row)

            return Response(
                {
                    "ok": True,
                    "connection_mode": ConnectionMode.ML,
                    "base_url": ml_base,
                    "ml_base_url": ml_base,
                    "server_id": server_id,
                    "server_name": name,
                    "cameras": cameras,
                    "count": len(cameras),
                    "health": health,
                }
            )

        # ——— Django mode (full remote CIIS) ———
        token = resolve_remote_token(request, ser.validated_data.get("auth_token"))
        if not token:
            return Response(
                {
                    "ok": False,
                    "error": (
                        "Enter an API token for the remote server (your own login token "
                        "is no longer sent to other servers)."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not base:
            return Response(
                {"ok": False, "error": "Django server URL is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        health = probe_health(base, token)
        if not health.get("ok"):
            return Response(
                {"ok": False, "error": health.get("error") or "Connection failed", "health": health},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        cams = fetch_remote_cameras(base, token)
        if not cams.get("ok"):
            return Response(cams, status=status.HTTP_502_BAD_GATEWAY)

        from urllib.parse import urlparse, urlunparse

        ml_root = ml_base
        if not ml_root:
            parsed = urlparse(base)
            if parsed.port == 8000 and parsed.hostname:
                ml_root = urlunparse((parsed.scheme, f"{parsed.hostname}:8100", "", "", "", ""))
            else:
                ml_root = base

        server_id = None
        if do_save:
            server, _created = RemoteServer.objects.update_or_create(
                name=name,
                defaults={
                    "connection_mode": ConnectionMode.DJANGO,
                    "location_code": location_code,
                    "base_url": base,
                    "ml_base_url": ml_root if ml_base else "",
                    "auth_token": token,
                    "is_active": True,
                    "created_by": request.user,
                    "cached_cameras": cams.get("cameras") or [],
                    "cameras_fetched_at": timezone.now(),
                },
            )
            if not ml_base and not server.ml_base_url:
                server.ml_base_url = ml_root
                server.save(update_fields=["ml_base_url", "updated_at"])
            mark_server_health(server, ok=True, error="")
            server_id = server.pk
            cameras = _attach_proxy_urls(server_id, cams.get("cameras") or [])
        else:
            cameras = []
            target = quote(_seal_ephemeral_target(base, ml_root), safe="")
            for cam in cams.get("cameras") or []:
                row = _browser_camera_row(cam)
                key = (row.get("ml_stream_key") or "").strip()
                if key:
                    row["ml_live_stream_url"] = (
                        f"/api/ops/ephemeral-mjpeg/?base_url={quote(base, safe='')}"
                        f"&ml_base_url={quote(ml_root, safe='')}"
                        f"&stream_key={quote(key, safe='')}"
                        f"&kind=live"
                        f"&remote_token={quote(_seal_remote_token(token), safe='')}"
                        f"&target={target}"
                    )
                cameras.append(row)

        return Response(
            {
                "ok": True,
                "connection_mode": ConnectionMode.DJANGO,
                "base_url": base,
                "ml_base_url": ml_root,
                "server_id": server_id,
                "server_name": name,
                "cameras": cameras,
                "count": len(cameras),
                "health": health,
            }
        )


class RemoteMjpegProxyView(APIView):
    """Proxy MJPEG (or single JPEG snapshot) from a saved remote server's ML service."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, pk):
        user = _ops_user_from_request(request)
        if user is None:
            return Response({"detail": "Authentication required."}, status=status.HTTP_401_UNAUTHORIZED)
        server = _scoped_servers(user).filter(pk=pk, is_active=True).first()
        if server is None:
            return Response({"detail": "Server not found."}, status=status.HTTP_404_NOT_FOUND)

        stream_key = (request.query_params.get("stream_key") or "").strip()
        camera_id = (request.query_params.get("camera_id") or "").strip()
        kind = (request.query_params.get("kind") or "live").strip().lower()
        if not stream_key and camera_id:
            stream_key = f"cam-{camera_id}"
        if not stream_key:
            return Response(
                {"detail": "stream_key or camera_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return proxy_ml_stream(server, stream_key, kind, user=user)


def proxy_ml_stream(server: RemoteServer, stream_key: str, kind: str = "live", *, user=None):
    """Stream MJPEG (or one JPEG for kind=jpeg) of one camera from a server's ML service.

    MJPEG streams count against the global / per-user caps in ``stream_limits``.
    """
    ml_base = server.resolved_ml_base_url()
    candidates = _ml_stream_upstream_candidates(
        ml_base=ml_base,
        django_base=server.normalized_base_url(),
        stream_key=stream_key,
        kind=kind,
    )
    is_jpeg = kind in ("jpeg", "snapshot", "jpeg_raw", "raw_jpeg")

    def open_upstream():
        last_err = ""
        not_registered = False
        for url in candidates:
            try:
                resp = requests.get(
                    url,
                    stream=not is_jpeg,
                    timeout=(8, 12) if is_jpeg else (10, 60),
                    headers={"Accept": "image/jpeg,*/*" if is_jpeg else "*/*", **ml_auth_headers()},
                )
            except requests.RequestException as exc:
                last_err = str(exc)
                continue
            if resp.status_code == 200:
                return resp, "", False
            # ML answers 409/404 when the camera is missing from its live registry
            if resp.status_code in (404, 409):
                not_registered = True
            last_err = f"{url} → HTTP {resp.status_code}"
            resp.close()
        return None, last_err, not_registered

    if not is_jpeg and not stream_limits.try_acquire(user):
        return stream_limits.limit_response()
    try:
        upstream, last_err, not_registered = open_upstream()
        if upstream is None and not_registered:
            # Re-register with the RTSP URL in a POST body, then retry.
            rtsp_url = _resolve_stream_rtsp_url(server, stream_key)
            if _reregister_ml_camera(server, ml_base, stream_key, rtsp_url):
                upstream, last_err, _ = open_upstream()
    except Exception:
        if not is_jpeg:
            stream_limits.release(user)
        raise

    if upstream is None:
        if not is_jpeg:
            stream_limits.release(user)
        logger.warning("Ops stream %s on server %s failed: %s", stream_key, server.pk, _redact(last_err))
        return Response(
            {"detail": f"Could not open remote stream: {_redact(last_err)}"},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    if is_jpeg:
        try:
            body = upstream.content
        finally:
            upstream.close()
        response = HttpResponse(body, content_type="image/jpeg")
        response["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response["Pragma"] = "no-cache"
        return response

    content_type = upstream.headers.get(
        "Content-Type", "multipart/x-mixed-replace; boundary=frame"
    )

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=16 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    response = stream_limits.limited_streaming_response(generate(), user, content_type=content_type)
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response["Pragma"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


class RemoteWebRtcProxyView(APIView):
    """
    Viewing path: RTSP (via go2rtc) → WebRTC SDP answer for the browser.
    POST body = SDP offer (application/sdp or text/plain). Auth via session or ?token=.
    Falls back with 503 when GO2RTC_URL is unset — UI should use MJPEG.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, pk: int):
        """Capability probe for All Cities UI."""
        if _ops_user_from_request(request) is None:
            return Response({"detail": "Authentication required."}, status=status.HTTP_401_UNAUTHORIZED)
        from django.conf import settings

        enabled = bool(getattr(settings, "GO2RTC_ENABLED", False)) and _go2rtc_configured()
        return Response(
            {
                "webrtc_enabled": enabled,
                "video_mode": getattr(settings, "GO2RTC_VIDEO_MODE", "h264"),
            }
        )

    def post(self, request, pk: int):
        user = _ops_user_from_request(request)
        if user is None:
            return Response({"detail": "Authentication required."}, status=status.HTTP_401_UNAUTHORIZED)

        from django.conf import settings

        if not (getattr(settings, "GO2RTC_ENABLED", False) and _go2rtc_configured()):
            return Response(
                {
                    "detail": "WebRTC viewing path is not configured. Set GO2RTC_URL and start go2rtc.",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        server = _scoped_servers(user).filter(pk=pk, is_active=True).first()
        if server is None:
            return Response({"detail": "Server not found."}, status=status.HTTP_404_NOT_FOUND)

        stream_key = (request.query_params.get("stream_key") or "").strip()
        camera_id = (request.query_params.get("camera_id") or "").strip()
        if not stream_key and camera_id:
            stream_key = f"cam-{camera_id}"
        if not stream_key:
            return Response(
                {"detail": "stream_key or camera_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        rtsp_url = _resolve_stream_rtsp_url(server, stream_key)
        if not rtsp_url:
            return Response(
                {
                    "detail": (
                        f"No RTSP URL for {stream_key}. "
                        "Ensure the camera is synced and NVR credentials are set."
                    ),
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        name = _go2rtc_stream_name(pk, stream_key)
        # ensure_stream reuses a stream go2rtc already has, registers + warms otherwise,
        # all within ~10 s (go2rtc.WARM_TOTAL_TIMEOUT_SEC).
        if not _go2rtc_ensure_stream(name, rtsp_url):
            return Response(
                {
                    "detail": (
                        f"go2rtc could not decode {stream_key}. "
                        "Check NVR RTSP / ffmpeg on the go2rtc host."
                    ),
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        # Body may be raw SDP or JSON {"sdp": "..."}
        offer = ""
        content_type = (request.content_type or "").lower()
        if "application/json" in content_type:
            offer = (request.data.get("sdp") or request.data.get("offer") or "").strip()
        else:
            raw = request.body
            if isinstance(raw, (bytes, bytearray)):
                offer = raw.decode("utf-8", errors="replace").strip()
            else:
                offer = str(raw or "").strip()
        if not offer:
            return Response({"detail": "SDP offer required in body."}, status=status.HTTP_400_BAD_REQUEST)

        answer, err = _go2rtc_exchange_sdp(name, offer)
        if not answer:
            return Response(
                {"detail": err or "WebRTC negotiation failed."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        return HttpResponse(answer, content_type="application/sdp")


class RemoteMseTicketView(APIView):
    """
    Main-stream pass-through for the wall: registers the NVR RTSP in go2rtc as-is (H.265, no
    transcode) and returns a signed, short-lived WebSocket path for the /go2rtc relay.
    GET ?stream_key=cam-N | ?camera_id=N  ->  {"ws_path": "/go2rtc/api/ws?src=...&exp=...&sig=..."}
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, pk: int):
        user = _ops_user_from_request(request)
        if user is None:
            return Response({"detail": "Authentication required."}, status=status.HTTP_401_UNAUTHORIZED)
        if not (_go2rtc_configured() and _go2rtc_mse_enabled()):
            return Response(
                {"detail": "Main-stream pass-through is off. Set GO2RTC_URL and GO2RTC_TICKET_SECRET."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        server = _scoped_servers(user).filter(pk=pk, is_active=True).first()
        if server is None:
            return Response({"detail": "Server not found."}, status=status.HTTP_404_NOT_FOUND)

        stream_key = (request.query_params.get("stream_key") or "").strip()
        camera_id = (request.query_params.get("camera_id") or "").strip()
        if not stream_key and camera_id:
            stream_key = f"cam-{camera_id}"
        if not stream_key:
            return Response({"detail": "stream_key or camera_id is required."}, status=status.HTTP_400_BAD_REQUEST)

        rtsp_url = _resolve_stream_rtsp_url(server, stream_key)
        if not rtsp_url:
            return Response({"detail": f"No RTSP URL for {stream_key}."}, status=status.HTTP_404_NOT_FOUND)

        name = _go2rtc_mse_name(pk, stream_key)
        if not _go2rtc_ensure_passthrough(name, rtsp_url):
            return Response({"detail": "go2rtc is not reachable."}, status=status.HTTP_502_BAD_GATEWAY)

        exp, sig = _go2rtc_sign_ticket(name)
        ws_path = f"/go2rtc/api/ws?src={quote(name, safe='')}&exp={exp}&sig={sig}"
        return Response({"ws_path": ws_path}, headers={"Cache-Control": "no-store"})


class RemoteViewStreamView(APIView):
    """
    Viewing path: NVR RTSP → ffmpeg MJPEG (not the ML buffer).
    GET ?stream_key=cam-N&kind=mjpeg|jpeg&max_width=1920 (0 = native)&quality=main|sub

    quality=sub (wall tiles): the NVR's small sub-stream, decoded on the CPU, so tiles use no
    GPU memory. quality=main (default; full screen): the main stream, GPU decode when one has
    room. Every viewer of the same camera + quality shares one decoder.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, pk: int):
        user = _ops_user_from_request(request)
        if user is None:
            return Response({"detail": "Authentication required."}, status=status.HTTP_401_UNAUTHORIZED)

        server = _scoped_servers(user).filter(pk=pk, is_active=True).first()
        if server is None:
            return Response({"detail": "Server not found."}, status=status.HTTP_404_NOT_FOUND)

        stream_key = (request.query_params.get("stream_key") or "").strip()
        camera_id = (request.query_params.get("camera_id") or "").strip()
        if not stream_key and camera_id:
            stream_key = f"cam-{camera_id}"
        if not stream_key:
            return Response(
                {"detail": "stream_key or camera_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        rtsp_url = _resolve_stream_rtsp_url(server, stream_key)
        if not rtsp_url:
            return Response(
                {"detail": f"No RTSP URL for {stream_key}."},
                status=status.HTTP_404_NOT_FOUND,
            )

        from django.conf import settings
        from cameras.stream_utils import (
            capture_view_jpeg_frame,
            ffmpeg_available,
            generate_view_mjpeg_frames,
            sub_stream_url,
            view_share_key,
        )

        if not ffmpeg_available():
            return Response(
                {"detail": "ffmpeg is not available on the hub."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        kind = (request.query_params.get("kind") or "mjpeg").strip().lower()
        try:
            max_width = int(
                request.query_params.get("max_width")
                or getattr(settings, "VIEW_STREAM_MAX_WIDTH", 1920)
            )
        except (TypeError, ValueError):
            max_width = 1920
        # 0 used to mean native (4K) — that costs a full-size ffmpeg encode per viewer.
        cap = int(getattr(settings, "VIEW_STREAM_MAX_WIDTH_CAP", VIEW_STREAM_WIDTH_CAP))
        max_width = cap if max_width <= 0 else min(max_width, cap)
        fps = max(5, min(int(getattr(settings, "VIEW_STREAM_FPS", 15)), 30))
        q = max(2, min(int(getattr(settings, "VIEW_STREAM_JPEG_QUALITY", 3)), 12))

        quality = (request.query_params.get("quality") or "main").strip().lower()
        gpu = True
        if quality == "sub":
            sub = sub_stream_url(rtsp_url)
            if sub:
                rtsp_url = sub
                gpu = bool(getattr(settings, "VIEW_SUB_STREAM_GPU", False))
                max_width = 0  # already small; never upscale
            else:
                # NVR format without a known sub-stream: smaller main-stream preview instead
                max_width = min(max_width, int(getattr(settings, "VIEW_SUB_FALLBACK_WIDTH", 960)))
        share_key = view_share_key(rtsp_url, max_width=max_width, fps=fps, jpeg_quality=q)

        if kind in ("jpeg", "snapshot", "frame"):
            body = capture_view_jpeg_frame(rtsp_url, max_width=max_width, share_key=share_key, gpu=gpu)
            if not body:
                return Response(
                    {"detail": "Could not capture frame from NVR."},
                    status=status.HTTP_502_BAD_GATEWAY,
                )
            response = HttpResponse(body, content_type="image/jpeg")
            response["Cache-Control"] = "no-cache, no-store, must-revalidate"
            return response

        if not stream_limits.try_acquire(user):
            return stream_limits.limit_response()
        response = stream_limits.limited_streaming_response(
            generate_view_mjpeg_frames(
                rtsp_url,
                max_width=max_width,
                fps=fps,
                jpeg_quality=q,
                device=True if gpu else None,
            ),
            user,
            content_type="multipart/x-mixed-replace; boundary=frame",
        )
        response["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response["Pragma"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response


class EphemeralMjpegProxyView(APIView):
    """Quick-connect preview MJPEG (before a server is saved). IT Super Admin only.

    Only proxies to URLs QuickConnect produced for this preview (signed ``target``) or to
    the base / ML URL of a saved RemoteServer — never to an arbitrary URL (SSRF).
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        user = _ops_user_from_request(request)
        if user is None:
            return Response({"detail": "Authentication required."}, status=status.HTTP_401_UNAUTHORIZED)
        if not is_it_superadmin(user):
            return Response(
                {"detail": "Only IT Super Admin can open quick-connect previews."},
                status=status.HTTP_403_FORBIDDEN,
            )
        base = (request.query_params.get("base_url") or "").strip().rstrip("/")
        ml_base = (request.query_params.get("ml_base_url") or "").strip().rstrip("/") or base
        stream_key = (request.query_params.get("stream_key") or "").strip()
        kind = (request.query_params.get("kind") or "live").strip().lower()
        token = _open_remote_token(request.query_params.get("remote_token") or "")

        if not stream_key:
            return Response(
                {"detail": "ml_base_url (or base_url) and stream_key are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not ml_base:
            return Response(
                {"detail": "ml_base_url or base_url is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not (ml_base.startswith("http://") or ml_base.startswith("https://")):
            return Response({"detail": "Invalid ML URL."}, status=status.HTTP_400_BAD_REQUEST)

        wanted = {_norm_url(ml_base)} | ({_norm_url(base)} if base else set())
        target = _open_ephemeral_target(request.query_params.get("target") or "")
        signed = {_norm_url(u) for u in (target or ("", "")) if u}
        if not (wanted <= signed or wanted <= _registered_server_urls()):
            return Response(
                {"detail": "This URL is not a registered server or a current quick-connect preview."},
                status=status.HTTP_403_FORBIDDEN,
            )

        key = quote(stream_key, safe="")
        path = f"/live/cam/{key}/mjpeg/raw" if kind == "raw" else f"/live/cam/{key}/mjpeg"
        candidates = [
            urljoin(ml_base.rstrip("/") + "/", path.lstrip("/")),
        ]
        if base and base != ml_base:
            candidates.append(urljoin(base + "/", f"ml{path}"))
        headers = {"Accept": "*/*", **ml_auth_headers()}
        if token:
            headers["Authorization"] = f"Token {token}"

        if not stream_limits.try_acquire(user):
            return stream_limits.limit_response()

        upstream = None
        last_err = ""
        for url in candidates:
            try:
                upstream = requests.get(url, stream=True, timeout=(10, 60), headers=headers)
                if upstream.status_code == 200:
                    break
                last_err = f"{url} → HTTP {upstream.status_code}"
                upstream.close()
                upstream = None
            except requests.RequestException as exc:
                last_err = str(exc)
                upstream = None

        if upstream is None:
            stream_limits.release(user)
            return Response(
                {"detail": f"Could not open remote stream: {_redact(last_err)}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        content_type = upstream.headers.get(
            "Content-Type", "multipart/x-mixed-replace; boundary=frame"
        )

        def generate():
            try:
                for chunk in upstream.iter_content(chunk_size=16 * 1024):
                    if chunk:
                        yield chunk
            finally:
                upstream.close()

        response = stream_limits.limited_streaming_response(generate(), user, content_type=content_type)
        response["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response["Pragma"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response
