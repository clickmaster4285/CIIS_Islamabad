from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .distribution_views import (
    AssignCameraAPIView,
    AutoDistributeAPIView,
    DistributionBoardAPIView,
    GpuLoadAlertAcknowledgeAPIView,
    GpuLoadAlertListAPIView,
    PinCameraAPIView,
    ServerLoadAPIView,
    UnassignAllCamerasAPIView,
)
from .server_detail_views import CameraGpuEventListAPIView, ServerOverviewAPIView
from .views import (
    AllCitiesCameraSelectionAPIView,
    AllCitiesStreamsAPIView,
    AllCitiesWallLockAPIView,
    AnalyticsDashboardAPIView,
    AnalyticsEventLogAPIView,
    CityCamerasAPIView,
    CityControlGridAPIView,
    CityControlSectionAPIView,
    EphemeralMjpegProxyView,
    ProbeMlGpusAPIView,
    QuickConnectView,
    RemoteMjpegProxyView,
    RemoteServerViewSet,
    RemoteViewStreamView,
    RemoteWebRtcProxyView,
    RemoteMseTicketView,
)

router = DefaultRouter()
router.register(r"ops/servers", RemoteServerViewSet, basename="ops-remote-server")

urlpatterns = [
    path("ops/quick-connect/", QuickConnectView.as_view(), name="ops-quick-connect"),
    path("ops/probe-gpus/", ProbeMlGpusAPIView.as_view(), name="ops-probe-gpus"),
    # Alias — same handler (avoids stale clients / bookmarks hitting a missing path)
    path("ops/host-gpus/", ProbeMlGpusAPIView.as_view(), name="ops-host-gpus"),
    path(
        "ops/all-cities-streams/",
        AllCitiesStreamsAPIView.as_view(),
        name="ops-all-cities-streams",
    ),
    path(
        "ops/city-control/",
        CityControlGridAPIView.as_view(),
        name="ops-city-control",
    ),
    path(
        "ops/city-control/<str:city_id>/<str:section>/",
        CityControlSectionAPIView.as_view(),
        name="ops-city-control-section",
    ),
    path("ops/analytics/", AnalyticsDashboardAPIView.as_view(), name="ops-analytics"),
    path("ops/analytics/events/", AnalyticsEventLogAPIView.as_view(), name="ops-analytics-events"),
    path(
        "ops/city-cameras/<str:code>/",
        CityCamerasAPIView.as_view(),
        name="ops-city-cameras",
    ),
    path(
        "ops/all-cities-wall-lock/",
        AllCitiesWallLockAPIView.as_view(),
        name="ops-all-cities-wall-lock",
    ),
    path(
        "ops/all-cities-selection/",
        AllCitiesCameraSelectionAPIView.as_view(),
        name="ops-all-cities-selection",
    ),
    path(
        "ops/distribution/",
        DistributionBoardAPIView.as_view(),
        name="ops-distribution-board",
    ),
    path(
        "ops/distribution/assign/",
        AssignCameraAPIView.as_view(),
        name="ops-distribution-assign",
    ),
    path(
        "ops/distribution/auto/",
        AutoDistributeAPIView.as_view(),
        name="ops-distribution-auto",
    ),
    path(
        "ops/distribution/unassign-all/",
        UnassignAllCamerasAPIView.as_view(),
        name="ops-distribution-unassign-all",
    ),
    path(
        "ops/distribution/pin/",
        PinCameraAPIView.as_view(),
        name="ops-distribution-pin",
    ),
    path(
        "ops/servers/<int:pk>/overview/",
        ServerOverviewAPIView.as_view(),
        name="ops-server-overview",
    ),
    path(
        "ops/gpu-events/",
        CameraGpuEventListAPIView.as_view(),
        name="ops-gpu-events",
    ),
    path(
        "ops/servers/load/",
        ServerLoadAPIView.as_view(),
        name="ops-servers-load",
    ),
    path(
        "ops/gpu-alerts/",
        GpuLoadAlertListAPIView.as_view(),
        name="ops-gpu-alerts",
    ),
    path(
        "ops/gpu-alerts/<int:pk>/acknowledge/",
        GpuLoadAlertAcknowledgeAPIView.as_view(),
        name="ops-gpu-alert-ack",
    ),
    path(
        "ops/servers/<int:pk>/mjpeg/",
        RemoteMjpegProxyView.as_view(),
        name="ops-remote-mjpeg",
    ),
    path(
        "ops/servers/<int:pk>/webrtc/",
        RemoteWebRtcProxyView.as_view(),
        name="ops-remote-webrtc",
    ),
    path(
        "ops/servers/<int:pk>/mse/",
        RemoteMseTicketView.as_view(),
        name="ops-remote-mse",
    ),
    path(
        "ops/servers/<int:pk>/view/",
        RemoteViewStreamView.as_view(),
        name="ops-remote-view",
    ),
    path(
        "ops/ephemeral-mjpeg/",
        EphemeralMjpegProxyView.as_view(),
        name="ops-ephemeral-mjpeg",
    ),
    path("", include(router.urls)),
]
