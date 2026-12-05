"""ML server detail page: everything about one GPU node, and the camera ↔ GPU history."""

from __future__ import annotations

from datetime import timedelta

from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .gpu_events import event_dict, gpu_label
from .permissions import IsITSuperAdminOnly

_JOIN_ACTIONS = ("assigned", "moved", "restored")


def _detail_camera(cam, joined_at=None) -> dict:
    return {
        "id": cam.pk,
        "code": cam.code,
        "name": cam.name,
        "channel": cam.channel,
        "nvr_name": cam.nvr.name if cam.nvr_id else "",
        "site_code": cam.nvr.site.code if cam.nvr_id else cam.location,
        "site_name": cam.nvr.site.name if cam.nvr_id else "",
        "zone": cam.zone or "",
        "status": cam.status,
        "purposes": cam.purpose_labels(),
        "ml_server_id": cam.ml_server_id,
        "ml_server_name": cam.ml_server.name if cam.ml_server_id and cam.ml_server else "",
        "gpu_pinned": cam.gpu_pinned,
        "gpu_pinned_by": (
            (cam.gpu_pinned_by.get_full_name() or cam.gpu_pinned_by.username) if cam.gpu_pinned_by_id else ""
        ),
        "gpu_pinned_at": cam.gpu_pinned_at.isoformat() if cam.gpu_pinned_at else None,
        "gpu_offloaded_from_id": cam.gpu_offloaded_from_id,
        "gpu_offloaded_at": cam.gpu_offloaded_at.isoformat() if cam.gpu_offloaded_at else None,
        "gpu_offload_reason": cam.gpu_offload_reason or "",
        "on_server_since": joined_at.isoformat() if joined_at else None,
    }


class ServerOverviewAPIView(APIView):
    """GET /api/ops/servers/<pk>/overview/ — server, live load, its cameras, cameras removed from it."""

    permission_classes = [IsITSuperAdminOnly]

    def get(self, request, pk: int):
        from cameras.models import Camera

        from .gpu_guard import fetch_metrics
        from .models import CameraGpuEvent, GpuLoadAlert, RemoteServer
        from .server_load import limits, server_load_row

        server = (
            RemoteServer.objects.filter(pk=pk)
            .select_related("site")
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
            .first()
        )
        if server is None:
            return Response({"detail": "ML server not found."}, status=status.HTTP_404_NOT_FOUND)

        base = (server.resolved_ml_base_url() or "").strip()
        lim = limits()
        load = server_load_row(server, fetch_metrics(base) if base and server.is_active else None, lim)

        rel = ("nvr", "nvr__site", "ml_server", "gpu_pinned_by")
        assigned = list(Camera.objects.filter(is_active=True, ml_server=server).select_related(*rel).order_by("-gpu_pinned", "name", "id"))
        offloaded = list(
            Camera.objects.filter(is_active=True, gpu_offloaded_from=server, ml_server__isnull=True)
            .select_related(*rel)
            .order_by("-gpu_offloaded_at")
        )

        # When did each camera (last) join this server?
        joined: dict[int, object] = {}
        for cam_id, at in (
            CameraGpuEvent.objects.filter(server=server, action__in=_JOIN_ACTIONS, camera_id__in=[c.pk for c in assigned])
            .order_by("camera_id", "-created_at")
            .values_list("camera_id", "created_at")
        ):
            joined.setdefault(cam_id, at)

        now = timezone.now()
        events = CameraGpuEvent.objects.filter(Q(server=server) | Q(other_server=server))
        removal = ("offloaded", "evicted")
        stats = {
            "removed_24h": events.filter(server=server, action__in=removal, created_at__gte=now - timedelta(hours=24)).count(),
            "removed_7d": events.filter(server=server, action__in=removal, created_at__gte=now - timedelta(days=7)).count(),
            "restored_7d": events.filter(server=server, action="restored", created_at__gte=now - timedelta(days=7)).count(),
            "events_total": events.count(),
        }
        last_removal = events.filter(server=server, action__in=removal).order_by("-created_at").first()

        alerts = GpuLoadAlert.objects.filter(server=server).order_by("-created_at")[:10]
        return Response(
            {
                "server": {
                    "id": server.pk,
                    "name": server.name,
                    "ml_base_url": base,
                    "is_active": server.is_active,
                    "gpu_label": gpu_label(server),
                    "gpu_device": server.gpu_device,
                    "max_cameras": int(server.max_cameras or 0),
                    "site_name": server.site.name if server.site_id else "",
                    "site_code": server.site.code if server.site_id else (server.location_code or ""),
                    "last_health": server.last_health or "",
                    "last_seen_at": server.last_seen_at.isoformat() if server.last_seen_at else None,
                    "last_error": server.last_error or "",
                    "notes": server.notes or "",
                },
                "limits": lim,
                "load": load,
                "stats": {**stats, "last_removal": event_dict(last_removal) if last_removal else None},
                "cameras": [_detail_camera(c, joined.get(c.pk)) for c in assigned],
                "offloaded": [_detail_camera(c) for c in offloaded],
                "alerts": [
                    {
                        "id": a.pk,
                        "kind": a.kind,
                        "reason": a.reason,
                        "camera_labels": a.camera_labels or [],
                        "created_at": a.created_at.isoformat() if a.created_at else None,
                        "acknowledged": a.acknowledged_at is not None,
                    }
                    for a in alerts
                ],
            }
        )


class CameraGpuEventListAPIView(APIView):
    """GET /api/ops/gpu-events/?server_id=&camera_id=&action=&trigger=&days=&page=&page_size=

    ``server_id`` matches events on that server and moves away from it.
    ``action`` may be a comma list, or ``removals`` (offloaded + evicted).
    """

    permission_classes = [IsITSuperAdminOnly]

    def get(self, request):
        from .models import CameraGpuEvent

        qp = request.query_params
        qs = CameraGpuEvent.objects.all()
        try:
            if qp.get("server_id"):
                sid = int(qp["server_id"])
                qs = qs.filter(Q(server_id=sid) | Q(other_server_id=sid))
            if qp.get("camera_id"):
                qs = qs.filter(camera_id=int(qp["camera_id"]))
            if qp.get("days"):
                qs = qs.filter(created_at__gte=timezone.now() - timedelta(days=max(1, int(qp["days"]))))
            page = max(1, int(qp.get("page") or 1))
            size = max(1, min(200, int(qp.get("page_size") or 25)))
        except (TypeError, ValueError):
            return Response({"detail": "server_id, camera_id, days, page and page_size must be numbers."}, status=400)
        action = (qp.get("action") or "").strip().lower()
        if action == "removals":
            qs = qs.filter(action__in=("offloaded", "evicted"))
        elif action:
            qs = qs.filter(action__in=[a.strip() for a in action.split(",") if a.strip()])
        trigger = (qp.get("trigger") or "").strip().lower()
        if trigger == "guard":
            qs = qs.filter(trigger__startswith="guard")
        elif trigger:
            qs = qs.filter(trigger=trigger)
        search = (qp.get("q") or "").strip()
        if search:
            qs = qs.filter(Q(camera_label__icontains=search) | Q(camera_code__icontains=search) | Q(reason__icontains=search))

        total = qs.count()
        rows = qs.order_by("-created_at", "-id")[(page - 1) * size : page * size]
        return Response({"count": total, "page": page, "page_size": size, "results": [event_dict(e) for e in rows]})
