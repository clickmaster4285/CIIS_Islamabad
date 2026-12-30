import os
import logging
from django.db import transaction
from django.utils import timezone
from django.http import FileResponse, Http404
from django.core.files.base import ContentFile
from rest_framework import viewsets, status, filters
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.authtoken.models import Token
from rest_framework.serializers import ValidationError
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from django_filters.rest_framework import CharFilter, DjangoFilterBackend, FilterSet
from django.db.models import Exists, OuterRef, Q

logger = logging.getLogger(__name__)
from .models import (
    Staff,
    Attendance,
    User,
    LeaveType,
    LeaveRequest,
    PayrollRun,
    PayrollEntry,
)
from .permissions import IsAdminOrHR
from .permissions import (
    apply_location_filter,
    apply_source_location_filter,
    can_view_all_staff,
    get_location_scope,
    is_global_admin,
    location_admin_may_assign_role,
    may_manage_account,
    resolve_location_for_write,
    staff_in_scope,
    staff_location_q,
    GLOBAL_ADMIN_ROLE,
    LOCATION_ADMIN_ROLE,
    IsGlobalAdmin,
)
from . import list_options
from .module_catalog import SIDEBAR_MODULES
from .serializers import (
    StaffCreateSerializer,
    StaffSerializer,
    StaffListSerializer,
    StaffUpdateSerializer,
    LinkUserToStaffSerializer,
    UserCreateSerializer,
    LoginSerializer,
    LoginResponseSerializer,
    AttendanceSerializer,
    LeaveTypeSerializer,
    LeaveRequestSerializer,
    LeaveRequestCreateSerializer,
    PayrollRunSerializer,
    PayrollRunCreateSerializer,
    PayrollEntrySerializer,
)
from logs.middleware import create_activity_log
from decimal import Decimal
from config.media_views import attach_media_auth_cookie, clear_media_auth_cookie
from users.token_auth import issue_token


class WebLogoutView(APIView):
    """POST /api/auth/web-logout/ — cancel the login token on the server and drop the auth cookie."""

    def post(self, request):
        if isinstance(request.auth, Token):
            request.auth.delete()
        try:
            create_activity_log(request.user, request, "LOGOUT")
        except Exception:
            logger.exception("Failed to write logout activity log")
        return clear_media_auth_cookie(Response({"ok": True}))


class LoginView(APIView):
    """POST /api/auth/login/ with username & password. Returns token and user info. No auth required."""
    permission_classes = [AllowAny]
    authentication_classes = []  # No token/session needed for login

    def post(self, request):
        from users.login_guard import clear_failures, client_ip, is_locked_out, record_failure

        username = str(request.data.get("username") or "")
        ip = client_ip(request)
        if is_locked_out(username, ip):
            return Response(
                {"detail": "Too many wrong passwords. Try again later.", "code": "LOGIN_LOCKED"},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        try:
            serializer = LoginSerializer(data=request.data, context={"request": request})
            try:
                serializer.is_valid(raise_exception=True)
            except ValidationError:
                record_failure(username, ip)
                raise
            user = serializer.validated_data["user"]
            clear_failures(username, ip)
            mobile_session = None
            device_uuid = (request.data.get("device_uuid") or "").strip()
            if device_uuid:
                from logs.enforcement import DeviceRevoked, register_or_update_device, session_payload, start_mobile_session

                try:
                    device, created = register_or_update_device(user, request.data, request=request)
                    access = start_mobile_session(user, device, request=request, created_device=created)
                    mobile_session = session_payload(access)
                    create_activity_log(user, request, "LOGIN", source="mobile")
                except DeviceRevoked as exc:
                    return Response(
                        {"detail": str(exc), "code": "DEVICE_REVOKED"},
                        status=status.HTTP_403_FORBIDDEN,
                    )
                except ValidationError:
                    raise
                except Exception:
                    logger.exception("Mobile session registration failed during login")
            token = issue_token(user)
            # update(), not save(): a sign-in is not a change of the account that should sync to other servers.
            User.objects.filter(pk=user.pk).update(last_login=timezone.now())
            try:
                create_activity_log(user, request, "POST /api/auth/login (success)")
            except Exception:
                logger.exception("Failed to write login activity log")
            payload = {"token": token.key, "user": user}
            if mobile_session:
                payload["mobile_session"] = mobile_session
            response = Response(
                LoginResponseSerializer(payload).data,
                status=status.HTTP_200_OK,
            )
            return attach_media_auth_cookie(response, token.key, request)
        except ValidationError:
            try:
                create_activity_log(None, request, "POST /api/auth/login (failed)")
            except Exception:
                logger.exception("Failed to write failed-login activity log")
            raise
        except Exception:
            logger.exception("Login crashed")
            return Response(
                {
                    "detail": "Server error during login. Apply pending migrations (including mobile device tables) and check the Django log."
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


# -----------------------------
# User Views
# -----------------------------
class UserFilter(FilterSet):
    # Text filters: the model's choices do not know roles and locations added in Lists & Options.
    role = CharFilter()
    location = CharFilter()

    class Meta:
        model = User
        fields = ["role", "is_active", "location"]


class UserViewSet(viewsets.ModelViewSet):
    """ViewSet for managing users separately from staff"""
    queryset = User.objects.filter(is_deleted=False)
    permission_classes = [IsAdminOrHR]
    serializer_class = UserCreateSerializer
    filter_backends = [filters.SearchFilter, DjangoFilterBackend]
    search_fields = ["username", "email", "role", "full_name", "cnic", "employee_id"]
    filterset_class = UserFilter

    def get_queryset(self):
        qs = User.objects.filter(is_deleted=False)
        return apply_location_filter(qs, self.request.user, field="location")

    def perform_create(self, serializer):
        user = serializer.save()
        create_activity_log(
            self.request.user,
            self.request,
            f"Created user: {user.username} (ID: {user.id})",
        )

    def perform_update(self, serializer):
        if not may_manage_account(self.request.user, serializer.instance):
            raise PermissionDenied("Only the Super Admin can change administrator accounts.")
        user = serializer.save()
        create_activity_log(
            self.request.user,
            self.request,
            f"Updated user: {user.username} (ID: {user.id})",
        )

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.role == GLOBAL_ADMIN_ROLE:
            raise PermissionDenied("Admin accounts cannot be deleted.")
        if instance.role == LOCATION_ADMIN_ROLE and not is_global_admin(request.user):
            raise PermissionDenied("Only the global administrator can delete location administrators.")
        if instance.pk == request.user.pk:
            raise PermissionDenied("You cannot delete your own account.")
        if not may_manage_account(request.user, instance):
            raise PermissionDenied("You cannot delete an account above your own level.")
        instance.is_deleted = True
        instance.is_active = False
        instance.save(update_fields=["is_deleted", "is_active"])
        create_activity_log(
            request.user,
            request,
            f"Deleted user: {instance.username} (ID: {instance.id})",
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=["get"], permission_classes=[IsAuthenticated])
    def me(self, request):
        """Current logged-in user profile (any authenticated role)."""
        serializer = self.get_serializer(request.user)
        return Response(serializer.data)

    @action(
        detail=False,
        methods=["get"],
        url_path="modules/catalog",
        permission_classes=[IsGlobalAdmin],
    )
    def modules_catalog(self, request):
        """Sidebar modules Super Admin can grant to users."""
        return Response({"modules": SIDEBAR_MODULES})

    @action(detail=False, methods=["get"])
    def unlinked(self, request):
        """Get users that are not linked to any staff"""
        users = apply_location_filter(
            User.objects.filter(staff_profile__isnull=True, is_deleted=False),
            request.user,
            field="location",
        )
        serializer = self.get_serializer(users, many=True)
        return Response(serializer.data)


# -----------------------------
# Staff Views
# -----------------------------
class StaffViewSet(viewsets.ModelViewSet):
    """ViewSet for managing staff members"""
    permission_classes = [IsAdminOrHR]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    filter_backends = [filters.SearchFilter, DjangoFilterBackend, filters.OrderingFilter]
    search_fields = ["full_name", "cnic", "designation", "department", "employee_id", "personal_number", "phone_primary"]
    filterset_fields = ["department", "designation"]
    ordering_fields = ["full_name", "created_at"]

    def get_queryset(self):
        from logs.models import MobileAccessSession, MobileDevice

        qs = Staff.objects.select_related("user", "face_enrollment").filter(is_deleted=False)
        qs = apply_source_location_filter(
            qs, self.request.user, self.request.query_params.get("source_location")
        )
        unlinked = (self.request.query_params.get("unlinked") or "").strip().lower()
        if unlinked in ("1", "true", "yes"):
            # Unlinked rows have no user__location: scope them by the server / branch they belong to.
            qs = qs.filter(user__isnull=True)
            scope = get_location_scope(self.request.user)
            if scope:
                qs = qs.filter(staff_location_q(scope))
        else:
            qs = apply_location_filter(qs, self.request.user, field="user__location")
        installed = MobileDevice.objects.filter(
            user_id=OuterRef("user_id"),
            is_revoked=False,
            is_active=True,
        )
        logged_in = MobileAccessSession.objects.filter(
            user_id=OuterRef("user_id"),
            status=MobileAccessSession.STATUS_ACTIVE,
        )
        from django.db.models import Prefetch

        from recognition.models import FaceEnrollment

        return qs.annotate(
            mobile_app_installed=Exists(installed),
            mobile_logged_in=Exists(logged_in),
        ).prefetch_related(
            # Attendance face status on every row without loading the (large) embedding arrays.
            Prefetch(
                "face_enrollment",
                queryset=FaceEnrollment.objects.only(
                    "id", "staff_id", "is_trained", "is_enrolled", "total_images", "model_version", "updated_at"
                ),
            )
        )

    def get_serializer_class(self):
        if self.action == "create":
            return StaffCreateSerializer
        elif self.action in ["update", "partial_update"]:
            return StaffUpdateSerializer
        elif self.action == "list":
            return StaffListSerializer
        return StaffSerializer

    @staticmethod
    def _strip_multipart_photo_fields(request):
        """Uploaded files must not bind to the staff_photos JSON column."""
        data = request.data
        if not hasattr(data, "pop"):
            return
        if hasattr(data, "_mutable"):
            data._mutable = True
        try:
            data.pop("staff_photos", None)
        except TypeError:
            pass

    def create(self, request, *args, **kwargs):
        self._strip_multipart_photo_fields(request)
        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        self._strip_multipart_photo_fields(request)
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._strip_multipart_photo_fields(request)
        return super().partial_update(request, *args, **kwargs)

    def perform_create(self, serializer):
        """Create staff member without user account"""
        from .face_sync_async import background_face_sync
        from .staff_photos import apply_staff_photo_uploads

        # Photo changes trigger face enrollment from the Staff post_save signal; inside
        # this block it runs after commit on a background thread, not in the request.
        with background_face_sync():
            staff = serializer.save()
            apply_staff_photo_uploads(staff, self.request)
        create_activity_log(
            self.request.user,
            self.request,
            f"Created staff: {staff.full_name} (ID: {staff.id})"
        )

    def perform_update(self, serializer):
        """Update staff member"""
        from .face_sync_async import background_face_sync
        from .staff_photos import apply_staff_photo_uploads

        with background_face_sync():
            staff = serializer.save()
            apply_staff_photo_uploads(staff, self.request)
        create_activity_log(
            self.request.user,
            self.request,
            f"Updated staff: {staff.full_name}"
        )

    def perform_destroy(self, instance):
        """Delete the staff row and deactivate its login (only if the caller may manage that login)."""
        if instance.user and not may_manage_account(self.request.user, instance.user):
            raise PermissionDenied("This employee's login is above your level; ask the Super Admin.")
        if instance.user:
            instance.user.is_active = False
            instance.user.save(update_fields=["is_active"])
        instance.delete()
        create_activity_log(
            self.request.user, 
            self.request, 
            f"Deleted staff: {instance.full_name}"
        )

    @action(detail=True, methods=["post"])
    def link_user(self, request, pk=None):
        """Link an existing user to a staff member"""
        staff = self.get_object()
        
        if staff.user:
            return Response(
                {"error": "Staff member already has a linked user account."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        serializer = LinkUserToStaffSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        
        try:
            user = User.objects.get(id=serializer.validated_data["user_id"])
            staff.user = user
            staff.save()

            try:
                from ml.face_sync import sync_staff_identity_after_user_link

                sync_staff_identity_after_user_link(staff)
            except Exception:
                logger.exception("Staff face sync failed")

            create_activity_log(
                request.user,
                request,
                f"Linked user {user.username} to staff {staff.full_name}"
            )
            
            return Response(
                {"message": "User linked successfully", "staff": StaffSerializer(staff).data},
                status=status.HTTP_200_OK
            )
        except User.DoesNotExist:
            return Response(
                {"error": "User not found."},
                status=status.HTTP_404_NOT_FOUND
            )

    DOCUMENT_FIELDS = (
        "resume_file", "joining_letter_file", "contract_file",
        "id_proof_file", "tax_form_file", "certificates_file",
    )

    @action(detail=True, methods=["get"], url_path="document/(?P<field>[a-z_]+)")
    def document(self, request, pk=None, field=None):
        """Stream a staff document with Content-Disposition: attachment so it downloads."""
        if field not in self.DOCUMENT_FIELDS:
            raise Http404("Unknown document field.")
        staff = self.get_object()
        file_field = getattr(staff, field, None)
        if not file_field or not getattr(file_field, "name", None):
            raise Http404("No file.")
        path = file_field.path
        if not path or not os.path.isfile(path):
            raise Http404("File not found.")
        filename = os.path.basename(path)
        fh = open(path, "rb")
        response = FileResponse(fh, as_attachment=True, filename=filename)
        response["Content-Length"] = os.path.getsize(path)
        return response

    @action(detail=True, methods=["post"])
    def unlink_user(self, request, pk=None):
        """Unlink user from staff member"""
        staff = self.get_object()
        
        if not staff.user:
            return Response(
                {"error": "Staff member has no linked user account."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        user = staff.user
        deactivate = str(request.data.get("deactivate_user", False)).strip().lower() in ("1", "true", "yes")
        if deactivate and not may_manage_account(request.user, user):
            raise PermissionDenied("You cannot deactivate an account above your own level.")
        staff.user = None
        staff.save()

        if deactivate:
            user.is_active = False
            user.save(update_fields=["is_active"])
        
        create_activity_log(
            request.user,
            request,
            f"Unlinked user {user.username} from staff {staff.full_name}"
        )
        
        return Response(
            {"message": "User unlinked successfully"},
            status=status.HTTP_200_OK
        )

    @action(detail=True, methods=["get"], url_path="login-preview")
    def login_preview(self, request, pk=None):
        from users.staff_login import staff_login_preview

        staff = self.get_object()
        return Response(staff_login_preview(staff))

    @action(detail=True, methods=["post"])
    def create_user(self, request, pk=None):
        """Create a login for this staff member. Password is required; unique ID/email/profile come from the employee."""
        from users.staff_login import (
            infer_staff_location,
            infer_staff_role,
            normalize_login_id,
            staff_login_preview,
            unique_employee_login_id,
        )

        staff = self.get_object()
        if staff.user:
            return Response(
                {"error": "Staff member already has a linked user account."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        password = (request.data.get("password") or "").strip()
        if not password:
            return Response({"error": "Password is required."}, status=status.HTTP_400_BAD_REQUEST)
        # Same rules as every other password path (8+ chars, not common, not all digits).
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError as DjangoValidationError

        try:
            validate_password(password)
        except DjangoValidationError as exc:
            return Response({"error": " ".join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)

        preview = staff_login_preview(staff)
        login_id = normalize_login_id(request.data.get("username") or "") or unique_employee_login_id(staff)
        if len(login_id) < 3:
            return Response(
                {"error": "User ID must be at least 3 letters or numbers."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if User.objects.filter(username__iexact=login_id).exists():
            return Response(
                {"error": f"User ID '{login_id}' is already taken. Choose another."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        role = (request.data.get("role") or "").strip().upper() or infer_staff_role(staff)
        location = (request.data.get("location") or "").strip().upper() or infer_staff_location(staff) or ""
        valid_roles = list_options.labels("role")
        valid_locations = list_options.labels("location")
        if role == "ADMIN":
            location = ""
        else:
            # Location-scoped callers always create logins for their own site.
            location = resolve_location_for_write(request.user, location)

        if not role:
            return Response(
                {"error": "Role is required because this employee does not have a system role yet."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if role not in valid_roles:
            return Response(
                {"error": "Select a valid system role."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not location_admin_may_assign_role(request.user, role):
            return Response(
                {"error": "Only the Super Admin can give this role."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if role != "ADMIN" and not location:
            return Response(
                {"error": "Location is required because this employee does not have a posting location yet."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if role != "ADMIN" and location not in valid_locations:
            return Response(
                {"error": "Select a valid office location."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        email = (request.data.get("email") or staff.email or "").strip() or f"{login_id.lower()}@ciis.local"
        phone = (
            request.data.get("phone")
            or staff.phone_primary
            or staff.emergency_contact
            or "0000000000"
        )

        user_data = {
            "username": login_id,
            "email": email,
            "password": password,
            "role": role,
            "phone": phone,
            "location": location,
            "full_name": staff.full_name or login_id,
            "cnic": staff.cnic or "",
            "cell_no": staff.phone_primary or "",
            "address": staff.address or staff.street_address or "",
            "designation": staff.designation or "",
            "employee_id": staff.employee_id or login_id,
        }

        serializer = UserCreateSerializer(data=user_data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        user = serializer.save()

        staff.user = user
        staff_updates = ["user"]
        if not staff.employee_id:
            staff.employee_id = login_id
            staff_updates.append("employee_id")
        if not (staff.personal_number or "").strip():
            staff.personal_number = login_id
            staff_updates.append("personal_number")
        if not (staff.role_access_level or "").strip():
            staff.role_access_level = role
            staff_updates.append("role_access_level")
        if not (staff.email or "").strip() and email:
            staff.email = email
            staff_updates.append("email")
        if location and not (staff.branch_location or "").strip():
            staff.branch_location = location
            staff_updates.append("branch_location")
        staff.save()

        try:
            from ml.face_sync import sync_staff_identity_after_user_link

            sync_staff_identity_after_user_link(staff)
        except Exception:
            logger.exception("Staff face sync failed after linking user")

        create_activity_log(
            request.user,
            request,
            f"Created and linked user {user.username} for staff {staff.full_name}",
        )

        return Response(
            {
                "message": "User created and linked successfully",
                "login_id": login_id,
                "user": UserCreateSerializer(user).data,
                "staff": StaffSerializer(staff).data,
                "preview": preview,
            },
            status=status.HTTP_201_CREATED,
        )


# -----------------------------
# Attendance Views
# -----------------------------




class AttendanceViewSet(viewsets.ModelViewSet):
    queryset = Attendance.objects.all().order_by("-date", "-check_in")
    permission_classes = [IsAuthenticated]
    serializer_class = AttendanceSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ["user", "staff", "date", "user__role", "status", "source"]
    search_fields = ["user__username", "user__staff_profile__full_name", "staff__full_name"]
    ordering_fields = ["date", "check_in", "check_out"]

    def get_permissions(self):
        if self.request.method in ("GET", "HEAD", "OPTIONS"):
            return [IsAuthenticated()]
        return [IsAdminOrHR()]

    def _with_last_seen(self, records, many):
        from users.attendance_day import last_sightings_for

        context = self.get_serializer_context()
        rows = list(records) if many else [records]
        context["last_sightings"] = last_sightings_for(rows)
        return self.get_serializer(records, many=many, context=context)

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self._with_last_seen(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self._with_last_seen(queryset, many=True)
        return Response(serializer.data)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self._with_last_seen(instance, many=False)
        return Response(serializer.data)

    def get_queryset(self):
        qs = (
            Attendance.objects.filter(is_deleted=False)
            .select_related("user", "staff")
            .order_by("-date", "-check_in")
        )
        user = self.request.user
        qs = apply_source_location_filter(qs, user, self.request.query_params.get("source_location"))
        if can_view_all_staff(user):
            loc = get_location_scope(user)
            if loc:
                qs = qs.filter(Q(user__location=loc) | Q(staff__user__location=loc))
            return qs
        return qs.filter(Q(user=user) | Q(staff__user=user))

    @action(detail=True, methods=["get"], url_path="day")
    def day(self, request, pk=None):
        from users.attendance_day import build_attendance_day

        return Response(build_attendance_day(self.get_object()))

    def perform_create(self, serializer):
        # Default check_in to now when marking attendance
        extra = {}
        if not serializer.validated_data.get("check_in"):
            extra["check_in"] = timezone.now()
        attendance = serializer.save(**extra)
        
        create_activity_log(
            self.request.user,
            self.request,
            f"Marked attendance for {attendance.staff.full_name if attendance.staff_id else attendance.user.username}"
        )

    def perform_update(self, serializer):
        attendance = serializer.save()
        label = (
            attendance.staff.full_name
            if attendance.staff_id
            else (attendance.user.username if attendance.user_id else f"record {attendance.pk}")
        )
        create_activity_log(
            self.request.user,
            self.request,
            f"Updated attendance for {label} (ID: {attendance.id})",
        )

    def perform_destroy(self, instance):
        label = (
            instance.staff.full_name
            if instance.staff_id
            else (instance.user.username if instance.user_id else f"record {instance.pk}")
        )
        record_id = instance.id
        instance.delete()
        create_activity_log(
            self.request.user,
            self.request,
            f"Deleted attendance for {label} (ID: {record_id})",
        )

    @action(
        detail=False,
        methods=["post"],
        url_path="manual",
    )
    def manual(self, request):
        """Manual check-in/out for a staff member."""
        from users.attendance_service import AttendanceDecisionEngine

        staff_id = request.data.get("staff_id")
        action_type = request.data.get("action", "check_in")
        notes = request.data.get("notes", "")

        if not staff_id:
            return Response({"error": "staff_id is required"}, status=status.HTTP_400_BAD_REQUEST)
        if action_type not in ("check_in", "check_out"):
            return Response(
                {"error": "action must be check_in or check_out"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        staff = Staff.objects.filter(pk=staff_id, is_deleted=False).select_related("user").first()
        if not staff or not staff_in_scope(request.user, staff):
            return Response({"error": "Staff not found"}, status=status.HTTP_404_NOT_FOUND)

        now = timezone.now()
        today = timezone.localdate(now)
        if staff.user_id and staff.user and not staff.user.is_deleted:
            record, _ = Attendance.objects.get_or_create(
                user=staff.user,
                date=today,
                defaults={"staff": staff, "source": Attendance.SOURCE_MANUAL},
            )
            if record.staff_id is None:
                record.staff = staff
        else:
            record, _ = Attendance.objects.get_or_create(
                staff=staff,
                date=today,
                defaults={"source": Attendance.SOURCE_MANUAL},
            )

        if action_type == "check_in":
            if record.check_in:
                return Response(
                    {"error": "Already checked in today"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            record.check_in = now
            record.status = AttendanceDecisionEngine.determine_status(now)
            record.source = Attendance.SOURCE_MANUAL
            if notes:
                record.notes = notes
            record.save()
        else:
            if not record.check_in:
                return Response(
                    {"error": "Must check in first"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if record.check_out:
                return Response(
                    {"error": "Already checked out today"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            record.check_out = now
            if notes:
                record.notes = notes
            record.save()

        create_activity_log(
            request.user,
            request,
            f"Manual {action_type.replace('_', '-')} for {staff.full_name}",
        )
        return Response(AttendanceSerializer(record).data)

    @action(
        detail=False,
        methods=["post"],
        url_path="recognize",
        parser_classes=[MultiPartParser, FormParser, JSONParser],
    )
    def recognize(self, request):
        """Identify a face (ML node GPU engine) and optionally mark attendance."""
        from recognition.services.face_engine import get_face_engine
        from users.attendance_service import (
            mark_attendance_for_staff,
            staff_is_enrolled_for_attendance,
        )

        auto_mark = str(request.data.get("auto_mark", "true")).lower() in ("true", "1", "yes")
        source = request.data.get("source", Attendance.SOURCE_WEBCAM)
        if source not in (
            Attendance.SOURCE_WEBCAM,
            Attendance.SOURCE_CCTV,
            Attendance.SOURCE_MANUAL,
            Attendance.SOURCE_KIOSK,
        ):
            source = Attendance.SOURCE_WEBCAM

        image = request.FILES.get("image")
        image_b64 = request.data.get("image")
        image_bytes = None

        try:
            engine = get_face_engine()
        except Exception:
            return Response(
                {
                    "error": "Face recognition engine (ML server) is unavailable. Check that the ML service is running."
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        try:
            if image:
                image_bytes = image.read()
                frame = engine.decode_image(image_bytes)
            elif image_b64:
                frame = engine.decode_base64(str(image_b64))
            else:
                return Response(
                    {"error": "image file or base64 image is required."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        except (ValueError, Exception):
            return Response({"error": "Invalid image data"}, status=status.HTTP_400_BAD_REQUEST)

        # Matched against the one staff gallery (recognition.services.gallery_index).
        result = engine.identify_from_image(frame)

        if not result.get("matched"):
            return Response(
                {
                    "recognized": False,
                    "message": result.get("message") or "No matching staff face found.",
                    "similarity": result.get("confidence", 0),
                }
            )

        staff_id = result.get("staff_id")
        staff_profile = Staff.objects.filter(pk=staff_id).select_related("user").first()
        if not staff_profile:
            return Response(
                {
                    "recognized": False,
                    "message": "No matching staff face found in HR records.",
                    "similarity": result.get("confidence", 0),
                }
            )

        if not staff_is_enrolled_for_attendance(staff_profile):
            return Response(
                {
                    "recognized": False,
                    "message": "Staff member has no trained InsightFace enrollment.",
                    "similarity": result.get("confidence", 0),
                }
            )

        user = (
            staff_profile.user
            if staff_profile.user_id and not staff_profile.user.is_deleted
            else None
        )
        payload = {
            "recognized": True,
            "user_id": user.id if user else None,
            "staff_id": staff_profile.id,
            "username": user.username if user else None,
            "staff_name": staff_profile.full_name,
            "similarity": result.get("confidence", 0),
            "confidence": result.get("confidence", 0),
        }

        if not auto_mark:
            return Response(payload)

        action, attendance = mark_attendance_for_staff(
            staff_profile,
            source=source if source != Attendance.SOURCE_KIOSK else Attendance.SOURCE_WEBCAM,
            allow_checkout=True,
            confidence=float(result.get("confidence") or 0),
        )
        payload["attendance"] = action
        if attendance:
            payload["record_id"] = attendance.id
            payload["status"] = attendance.status

        if action in ("check_in", "check_out") and attendance and image_bytes:
            from recognition.services.snapshot_saver import _needs_proof, save_attendance_proof

            if _needs_proof(attendance, action):
                save_attendance_proof(attendance, action, image_bytes, f"staff{staff_profile.pk}_{action}_{timezone.localtime().strftime('%Y%m%d_%H%M%S')}.jpg")

        if action == "check_in":
            create_activity_log(
                request.user,
                request,
                f"Face check-in: {staff_profile.full_name} (similarity {result.get('confidence', 0):.2f})",
            )
        elif action == "check_out":
            create_activity_log(
                request.user,
                request,
                f"Face check-out: {staff_profile.full_name} (similarity {result.get('confidence', 0):.2f})",
            )

        return Response(payload)


# -----------------------------
# Leave Views
# -----------------------------
class LeaveTypeViewSet(viewsets.ModelViewSet):
    queryset = LeaveType.objects.filter(is_active=True).order_by("name")
    permission_classes = [IsAdminOrHR]
    serializer_class = LeaveTypeSerializer
    filterset_fields = ["code", "is_paid"]


class LeaveRequestViewSet(viewsets.ModelViewSet):
    queryset = LeaveRequest.objects.filter(is_deleted=False).order_by("-from_date")
    permission_classes = [IsAdminOrHR]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    filterset_fields = ["staff", "leave_type", "status"]
    search_fields = ["staff__full_name", "reason"]

    def get_serializer_class(self):
        if self.action == "create":
            return LeaveRequestCreateSerializer
        return LeaveRequestSerializer

    def get_queryset(self):
        qs = LeaveRequest.objects.filter(is_deleted=False).select_related(
            "staff", "staff__user", "leave_type"
        ).order_by("-from_date")
        scope = get_location_scope(self.request.user)
        if scope:
            qs = qs.filter(staff_location_q(scope, prefix="staff__"))
        return qs

    def perform_create(self, serializer):
        req = serializer.save()
        create_activity_log(
            self.request.user,
            self.request,
            f"Leave request created: {req.staff.full_name} - {req.leave_type.code}"
        )

    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request, pk=None):
        req = self.get_object()
        if req.status != "PENDING":
            return Response(
                {"error": "Only pending requests can be approved."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if req.staff.user_id and req.staff.user_id == request.user.pk:
            return Response(
                {"error": "You cannot approve your own leave request."},
                status=status.HTTP_403_FORBIDDEN,
            )
        req.status = "APPROVED"
        req.approved_by = request.user
        req.approved_at = timezone.now()
        req.rejection_reason = None
        req.save()
        create_activity_log(request.user, request, f"Approved leave request {req.id}")
        return Response(LeaveRequestSerializer(req, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="reject")
    def reject(self, request, pk=None):
        req = self.get_object()
        if req.status != "PENDING":
            return Response(
                {"error": "Only pending requests can be rejected."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        reason = request.data.get("rejection_reason", "")
        req.status = "REJECTED"
        req.approved_by = request.user
        req.approved_at = timezone.now()
        req.rejection_reason = reason or None
        req.save()
        create_activity_log(request.user, request, f"Rejected leave request {req.id}")
        return Response(LeaveRequestSerializer(req, context={"request": request}).data)


# -----------------------------
# Payroll Views
# -----------------------------
class PayrollRunViewSet(viewsets.ModelViewSet):
    queryset = PayrollRun.objects.all().order_by("-period_start")
    permission_classes = [IsAdminOrHR]
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ["status"]

    def get_serializer_class(self):
        if self.action == "create":
            return PayrollRunCreateSerializer
        return PayrollRunSerializer

    def get_queryset(self):
        qs = PayrollRun.objects.all().order_by("-period_start")
        scope = get_location_scope(self.request.user)
        if scope:
            # A location's HR sees only the runs created at that location.
            qs = qs.filter(created_by__location=scope)
        return qs

    def perform_create(self, serializer):
        run = serializer.save(created_by=self.request.user)
        create_activity_log(
            self.request.user,
            self.request,
            f"Payroll run created: {run.period_label}",
        )

    def perform_destroy(self, instance):
        if instance.status != "DRAFT":
            raise PermissionDenied("Only draft payroll runs can be deleted.")
        instance.delete()

    @action(detail=True, methods=["post"], url_path="process")
    def process_run(self, request, pk=None):
        """Create payroll entries from staff with salary and set run to PROCESSED."""
        self.get_object()  # scope / 404 check
        with transaction.atomic():
            # Lock the row so two clicks cannot process the same run twice.
            run = PayrollRun.objects.select_for_update().get(pk=pk)
            if run.status not in ("DRAFT", None):
                return Response(
                    {"error": "Run already processed or locked."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # Unscoped (Super Admin): all locations, HQ copies of city staff included.
            # Location-scoped HR: only their own site's staff. Deleted staff are not paid.
            staff_qs = Staff.objects.filter(is_deleted=False).exclude(salary__isnull=True)
            scope = get_location_scope(request.user)
            if scope:
                staff_qs = staff_qs.filter(staff_location_q(scope))
            # Salary is encrypted in the DB, so "not zero" is checked in Python, not SQL.
            staff_with_salary = [s for s in staff_qs if s.salary]
            total_gross = Decimal("0")
            total_net = Decimal("0")
            for staff in staff_with_salary:
                basic = staff.salary or Decimal("0")
                allowances = Decimal("0")
                gross = basic + allowances
                tax = Decimal("0")
                eobi = Decimal("0")
                other = Decimal("0")
                net = gross - tax - eobi - other
                PayrollEntry.objects.update_or_create(
                    run=run,
                    staff=staff,
                    defaults={
                        "basic_salary": basic,
                        "allowances": allowances,
                        "gross_salary": gross,
                        "income_tax": tax,
                        "eobi_or_sss": eobi,
                        "other_deductions": other,
                        "net_salary": net,
                    },
                )
                total_gross += gross
                total_net += net
            run.employee_count = len(staff_with_salary)
            run.total_gross = total_gross
            run.total_net = total_net
            run.status = "PROCESSED"
            run.processed_at = timezone.now()
            run.save()
        create_activity_log(request.user, request, f"Processed payroll run {run.period_label}")
        return Response(PayrollRunSerializer(run, context={"request": request}).data)