from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    InfraAlertRuleViewSet,
    InfraAlertViewSet,
    InfraDeviceViewSet,
    InfraEventViewSet,
    InfraNvrExportView,
    InfraOverviewView,
    InfraRefreshView,
    InfraReportView,
    InfraSiteViewSet,
)

router = DefaultRouter()
router.register(r"infra/sites", InfraSiteViewSet, basename="infra-site")
router.register(r"infra/devices", InfraDeviceViewSet, basename="infra-device")
router.register(r"infra/alert-rules", InfraAlertRuleViewSet, basename="infra-alert-rule")
router.register(r"infra/alerts", InfraAlertViewSet, basename="infra-alert")
router.register(r"infra/events", InfraEventViewSet, basename="infra-event")

from .views_lane import (
    LaneDeviceAlarmView,
    LaneDeviceDetailView,
    LaneDeviceListView,
    LaneDeviceLogsView,
    LaneDeviceSendFacesView,
    LaneDeviceTestView,
)

urlpatterns = [
    path("infra/lane-devices/", LaneDeviceListView.as_view(), name="lane-devices"),
    path("infra/lane-devices/<int:pk>/", LaneDeviceDetailView.as_view(), name="lane-device"),
    path("infra/lane-devices/<int:pk>/test/", LaneDeviceTestView.as_view(), name="lane-device-test"),
    path("infra/lane-devices/<int:pk>/alarm/", LaneDeviceAlarmView.as_view(), name="lane-device-alarm"),
    path("infra/lane-devices/<int:pk>/send-faces/", LaneDeviceSendFacesView.as_view(), name="lane-device-faces"),
    path("infra/lane-devices/<int:pk>/logs/", LaneDeviceLogsView.as_view(), name="lane-device-logs"),
    path("infra/overview/", InfraOverviewView.as_view(), name="infra-overview"),
    path("infra/reports/", InfraReportView.as_view(), name="infra-reports"),
    path("infra/reports/nvr-export/", InfraNvrExportView.as_view(), name="infra-nvr-export"),
    path("infra/refresh/", InfraRefreshView.as_view(), name="infra-refresh"),
    path("", include(router.urls)),
]
