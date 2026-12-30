from django.urls import path, include
from rest_framework.routers import DefaultRouter
from logs.device_views import LogoutView
from .alpha_integration import AlphaEmployeeExportView, AlphaFaceExportView, AlphaFaceImageView
from .list_views import ListsView, ManageListOptionView, ManageListsView
from .views import (
    WebLogoutView,
    StaffViewSet,
    AttendanceViewSet,
    LoginView,
    UserViewSet,
    LeaveTypeViewSet,
    LeaveRequestViewSet,
    PayrollRunViewSet,
)

router = DefaultRouter()
router.register(r"staff", StaffViewSet, basename="staff")
router.register(r"attendance", AttendanceViewSet, basename="attendance")
router.register(r"users", UserViewSet, basename="users")
router.register(r"leave-types", LeaveTypeViewSet, basename="leave-type")
router.register(r"leave-requests", LeaveRequestViewSet, basename="leave-request")
router.register(r"payroll-runs", PayrollRunViewSet, basename="payroll-run")

urlpatterns = [
    path("integration/alpha/employees/", AlphaEmployeeExportView.as_view(), name="alpha-employee-export"),
    path("integration/alpha/faces/", AlphaFaceExportView.as_view(), name="alpha-face-export"),
    path("integration/alpha/faces/<int:entry_id>/image/", AlphaFaceImageView.as_view(), name="alpha-face-image"),
    path("auth/login/", LoginView.as_view(), name="login"),
    path("auth/login", LoginView.as_view(), name="login-no-slash"),
    path("auth/logout/", LogoutView.as_view(), name="logout"),
    path("auth/web-logout/", WebLogoutView.as_view(), name="web-logout"),
    path("lists/", ListsView.as_view(), name="lists"),
    path("lists/manage/", ManageListsView.as_view(), name="lists-manage"),
    path("lists/manage/<int:pk>/", ManageListOptionView.as_view(), name="lists-manage-option"),
    path("auth/logout", LogoutView.as_view(), name="logout-no-slash"),
    path("", include(router.urls)),
]