"""GET /api/cameras/<id>/view/ — a camera straight from its NVR, with no AI server needed.

?kind=jpeg   one still picture, over the NVR's web port (Hikvision ISAPI), else from its video port
?kind=mjpeg  live video from the NVR's video port; &quality=main for the full-size stream
"""

from __future__ import annotations

import logging
import socket

import requests
from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse
from requests.auth import HTTPDigestAuth
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from ops_central import stream_limits

from .access import camera_location_scope, camera_scope_q
from .models import Camera, Nvr, NvrBrand
from .nvr_discovery import logical_channel
from .stream_utils import (
    capture_view_jpeg_frame,
    ffmpeg_available,
    generate_view_mjpeg_frames,
    sub_stream_url,
    view_share_key,
)

logger = logging.getLogger(__name__)

PICTURE_CACHE_SEC = 1  # several viewers of one camera ask the NVR once a second at most
MAIN_WIDTH = 1280
SUB_FALLBACK_WIDTH = 640


def nvr_picture(camera: Camera) -> bytes | None:
    """One JPEG from the NVR's web API. None when the NVR has no such API or gives no picture."""
    nvr = camera.nvr
    if nvr.brand == NvrBrand.DAHUA:
        return None
    port = int(nvr.http_port or 80)
    scheme = "https" if port == 443 else "http"
    url = f"{scheme}://{nvr.ip_address}:{port}/ISAPI/Streaming/channels/{logical_channel(camera.channel)}01/picture"
    try:
        res = requests.get(
            url,
            auth=HTTPDigestAuth((nvr.username or "").strip(), nvr.password or ""),
            timeout=(3, 6),
            verify=False,  # NVRs use self-signed certificates
        )
    except requests.RequestException as exc:
        logger.info("No picture from NVR %s for camera %s: %s", nvr.pk, camera.pk, type(exc).__name__)
        return None
    return res.content if res.status_code == 200 and res.content[:2] == b"\xff\xd8" else None


def video_port_open(nvr: Nvr) -> bool:
    try:
        socket.create_connection((nvr.ip_address, int(nvr.port or 554)), timeout=2).close()
        return True
    except OSError:
        return False


class CameraNvrView(APIView):
    # <img> cannot send a header, so the login cookie is accepted too (_request_user).
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, pk: int):
        from .views import _request_user

        user = _request_user(request)
        if user is None:
            return Response({"detail": "Authentication required."}, status=status.HTTP_401_UNAUTHORIZED)
        camera = (
            Camera.objects.select_related("nvr", "nvr__site")
            .filter(camera_scope_q(camera_location_scope(user)), pk=pk, is_active=True)
            .first()
        )
        if camera is None:
            return Response({"detail": "Camera not found."}, status=status.HTTP_404_NOT_FOUND)
        if (request.query_params.get("kind") or "").lower() == "mjpeg":
            return self._video(request, user, camera)
        return self._picture(camera)

    def _picture(self, camera: Camera):
        key = f"camera-nvr-picture:{camera.pk}"
        picture = cache.get(key)
        if not picture:
            picture = nvr_picture(camera)
            if not picture and ffmpeg_available() and video_port_open(camera.nvr):
                url, width = self._source(camera, "sub")
                picture = capture_view_jpeg_frame(
                    url, max_width=width, share_key=view_share_key(url, **self._output(width)), gpu=False
                )
            if not picture:
                return Response({"detail": "No picture from the NVR."}, status=status.HTTP_502_BAD_GATEWAY)
            cache.set(key, picture, PICTURE_CACHE_SEC)
        response = HttpResponse(picture, content_type="image/jpeg")
        response["Cache-Control"] = "no-store"
        return response

    def _video(self, request, user, camera: Camera):
        # Checked first, so the page can switch to pictures at once instead of waiting for a timeout.
        if not ffmpeg_available() or not video_port_open(camera.nvr):
            return Response(
                {"detail": "The NVR's video port cannot be reached."}, status=status.HTTP_503_SERVICE_UNAVAILABLE
            )
        quality = "main" if request.query_params.get("quality") == "main" else "sub"
        url, width = self._source(camera, quality)
        if not stream_limits.try_acquire(user):
            return stream_limits.limit_response()
        response = stream_limits.limited_streaming_response(
            generate_view_mjpeg_frames(url, device=True if quality == "main" else None, **self._output(width)),
            user,
            content_type="multipart/x-mixed-replace; boundary=frame",
        )
        response["Cache-Control"] = "no-store"
        response["X-Accel-Buffering"] = "no"
        return response

    @staticmethod
    def _source(camera: Camera, quality: str) -> tuple[str, int]:
        """(stream address, width limit); 0 = leave the size as it is."""
        main = camera.effective_stream_url() or ""
        if quality == "main":
            return main, MAIN_WIDTH
        small = sub_stream_url(main)
        return (small, 0) if small else (main, SUB_FALLBACK_WIDTH)

    @staticmethod
    def _output(width: int) -> dict:
        return {"max_width": width, "fps": settings.VIEW_STREAM_FPS, "jpeg_quality": settings.VIEW_STREAM_JPEG_QUALITY}
