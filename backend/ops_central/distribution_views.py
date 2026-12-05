"""Distribution API views for IT Super Admin camera ↔ ML assignment."""

from __future__ import annotations

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from cameras.models import Camera
from ops_central.models import RemoteServer

from .distribution import (
    apply_auto_distribute,
    assign_camera_to_server,
    build_distribution_board,
    preview_auto_distribute,
    unassign_all_cameras_from_server,
)
from .permissions import IsITSuperAdminOnly
from .serializers import AssignCameraSerializer, AutoDistributeSerializer, UnassignAllCamerasSerializer


class DistributionBoardAPIView(APIView):
    """GET board: unassigned + per-ML-server camera lists."""

    permission_classes = [IsITSuperAdminOnly]

    def get(self, request):
        site_id = request.query_params.get("site_id")
        location_code = (request.query_params.get("location_code") or "").strip()
        parsed_site = None
        if site_id not in (None, ""):
            try:
                parsed_site = int(site_id)
            except (TypeError, ValueError):
                return Response({"detail": "Invalid site_id."}, status=status.HTTP_400_BAD_REQUEST)
        board = build_distribution_board(site_id=parsed_site, location_code=location_code)
        return Response(board)


class AssignCameraAPIView(APIView):
    """POST assign/move/unassign a camera to an ML server (routes live registration)."""

    permission_classes = [IsITSuperAdminOnly]

    def post(self, request):
        if "ml_server_id" not in request.data:
            return Response(
                {"detail": "ml_server_id is required (use null to unassign)."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        ser = AssignCameraSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        camera_id = ser.validated_data["camera_id"]
        ml_server_id = ser.validated_data.get("ml_server_id")
        enforce = ser.validated_data.get("enforce_capacity", True)

        if not Camera.objects.filter(pk=camera_id).exists():
            return Response({"detail": "Camera not found."}, status=status.HTTP_404_NOT_FOUND)
        if ml_server_id is not None and not RemoteServer.objects.filter(
            pk=ml_server_id, is_active=True
        ).exists():
            return Response({"detail": "ML server not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            result = assign_camera_to_server(
                camera_id,
                ml_server_id,
                enforce_capacity=bool(enforce),
                actor=request.user,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Camera.DoesNotExist:
            return Response({"detail": "Camera not found."}, status=status.HTTP_404_NOT_FOUND)
        except RemoteServer.DoesNotExist:
            return Response({"detail": "ML server not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(result)


class AutoDistributeAPIView(APIView):
    """POST preview or apply balanced camera distribution across ML servers."""

    permission_classes = [IsITSuperAdminOnly]

    def post(self, request):
        ser = AutoDistributeSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        site_id = ser.validated_data.get("site_id")
        location_code = (ser.validated_data.get("location_code") or "").strip()
        dry_run = bool(ser.validated_data.get("dry_run"))
        apply = bool(ser.validated_data.get("apply", True))
        try:
            if dry_run or not apply:
                result = preview_auto_distribute(site_id=site_id, location_code=location_code)
                result["applied"] = False
                result["moved"] = 0
            else:
                result = apply_auto_distribute(
                    site_id=site_id,
                    location_code=location_code,
                    dry_run=False,
                    actor=request.user,
                )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(result)


class UnassignAllCamerasAPIView(APIView):
    """POST unassign every camera currently on a given ML server."""

    permission_classes = [IsITSuperAdminOnly]

    def post(self, request):
        ser = UnassignAllCamerasSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        ml_server_id = ser.validated_data["ml_server_id"]
        if not RemoteServer.objects.filter(pk=ml_server_id).exists():
            return Response({"detail": "ML server not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            result = unassign_all_cameras_from_server(ml_server_id, actor=request.user)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(result)


# ——— GPU load guard: pin important cameras + overload alerts (Admin / IT Admin / IT Super Admin) ———


def _gpu_alert_dict(a) -> dict:
    return {
        "id": a.pk,
        "server_id": a.server_id,
        "server_name": a.server_name or (a.server.name if a.server_id and a.server else ""),
        "kind": a.kind,
        "reason": a.reason,
        "camera_ids": a.camera_ids or [],
        "camera_labels": a.camera_labels or [],
        "metrics": a.metrics or {},
        "max_cameras_before": a.max_cameras_before,
        "max_cameras_after": a.max_cameras_after,
        "created_at": a.created_at.isoformat() if a.created_at else None,
        "acknowledged": a.acknowledged_at is not None,
        "acknowledged_by": (
            (a.acknowledged_by.get_full_name() or a.acknowledged_by.username) if a.acknowledged_by_id else ""
        ),
        "acknowledged_at": a.acknowledged_at.isoformat() if a.acknowledged_at else None,
    }


class GpuLoadAlertListAPIView(APIView):
    """GET /api/ops/gpu-alerts/?scope=recent|open — unacknowledged plus the last 7 days."""

    def get(self, request):
        from datetime import timedelta

        from django.db.models import Q
        from django.utils import timezone

        from .gpu_guard import can_pin
        from .models import GpuLoadAlert

        if not can_pin(request.user):
            return Response({"detail": "Only administrators receive GPU load alerts."}, status=status.HTTP_403_FORBIDDEN)
        qs = GpuLoadAlert.objects.select_related("server", "acknowledged_by")
        open_qs = qs.filter(acknowledged_at__isnull=True)
        if (request.query_params.get("scope") or "recent").strip().lower() == "open":
            rows_qs = open_qs
        else:
            rows_qs = qs.filter(Q(acknowledged_at__isnull=True) | Q(created_at__gte=timezone.now() - timedelta(days=7)))
        try:
            limit = max(1, min(200, int(request.query_params.get("limit") or 50)))
        except (TypeError, ValueError):
            return Response({"detail": "limit must be a number."}, status=status.HTTP_400_BAD_REQUEST)
        rows = list(rows_qs.order_by("-created_at")[:limit])
        return Response({"open_count": open_qs.count(), "results": [_gpu_alert_dict(a) for a in rows]})


class GpuLoadAlertAcknowledgeAPIView(APIView):
    """POST /api/ops/gpu-alerts/<id>/acknowledge/"""

    def post(self, request, pk: int):
        from django.utils import timezone

        from .gpu_guard import can_pin
        from .models import GpuLoadAlert

        if not can_pin(request.user):
            return Response({"detail": "Only administrators can acknowledge GPU alerts."}, status=status.HTTP_403_FORBIDDEN)
        alert = GpuLoadAlert.objects.select_related("server", "acknowledged_by").filter(pk=pk).first()
        if alert is None:
            return Response({"detail": "Alert not found."}, status=status.HTTP_404_NOT_FOUND)
        if alert.acknowledged_at is None:
            alert.acknowledged_at = timezone.now()
            alert.acknowledged_by = request.user
            alert.save(update_fields=["acknowledged_at", "acknowledged_by"])
        return Response(_gpu_alert_dict(alert))


class PinCameraAPIView(APIView):
    """POST /api/ops/distribution/pin/ {camera_id, pinned} — pinned cameras always keep their GPU.

    Pinning a camera the GPU guard removed puts it back on that server (bumping an un-pinned one).
    """

    def post(self, request):
        from .gpu_guard import can_pin, set_camera_pinned

        if not can_pin(request.user):
            return Response(
                {"detail": "Only Admin, IT Admin or IT Super Admin can pin cameras."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            camera_id = int(request.data.get("camera_id"))
        except (TypeError, ValueError):
            return Response({"detail": "camera_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        pinned = request.data.get("pinned", True)
        if isinstance(pinned, str):
            pinned = pinned.strip().lower() in ("1", "true", "yes", "on")
        try:
            result = set_camera_pinned(camera_id, bool(pinned), request.user)
        except Camera.DoesNotExist:
            return Response({"detail": "Camera not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(result)


class ServerLoadAPIView(APIView):
    """GET /api/ops/servers/load/ — live GPU / CPU / RAM load of every active ML server."""

    permission_classes = [IsITSuperAdminOnly]

    def get(self, request):
        from .server_load import collect_server_loads

        return Response(collect_server_loads())
