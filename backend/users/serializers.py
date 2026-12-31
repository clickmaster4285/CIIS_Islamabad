from rest_framework import serializers
from django.utils import timezone
from .models import (
    User,
    Staff,
    Attendance,
    LeaveType,
    LeaveRequest,
    PayrollRun,
    PayrollEntry,
)
from django.contrib.auth import authenticate
from .permissions import (
    GLOBAL_ADMIN_ROLE,
    LOCATION_ADMIN_ROLE,
    get_location_scope,
    is_global_admin,
    location_admin_may_assign_role,
)
from . import list_options
from .module_catalog import normalize_allowed_modules


# -----------------------------
# Login Serializers
# -----------------------------
class LoginSerializer(serializers.Serializer):
    username = serializers.CharField(write_only=True)
    password = serializers.CharField(write_only=True, style={"input_type": "password"})

    def validate(self, data):
        username = data.get("username")
        password = data.get("password")
        if not username or not password:
            raise serializers.ValidationError("Username and password are required.")
        user = authenticate(request=self.context.get("request"), username=username, password=password)
        if not user:
            raise serializers.ValidationError("Invalid username or password.")
        if not user.is_active:
            raise serializers.ValidationError("User account is disabled.")
        if getattr(user, "is_deleted", False):
            raise serializers.ValidationError("User account is disabled.")
        data["user"] = user
        return data


class LoginResponseSerializer(serializers.Serializer):
    token = serializers.CharField(read_only=True)
    user = serializers.SerializerMethodField()
    mobile_session = serializers.SerializerMethodField()

    def get_mobile_session(self, obj):
        return obj.get("mobile_session")

    def get_user(self, obj):
        user = obj["user"]
        return {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "role": user.role,
            "phone": user.phone,
            "location": user.location or "",
            "full_name": user.full_name or "",
            "cnic": user.cnic or "",
            "office_phone_1": user.office_phone_1 or "",
            "office_phone_2": user.office_phone_2 or "",
            "fax_no": user.fax_no or "",
            "cell_no": user.cell_no or user.phone or "",
            "address": user.address or "",
            "designation": user.designation or "",
            "employee_id": user.employee_id or "",
            "posting_date": user.posting_date.isoformat() if user.posting_date else None,
            "collectorate": user.collectorate or "",
            "effective_date": user.effective_date.isoformat() if user.effective_date else None,
            "we_boc_role": user.we_boc_role or "",
            "is_active": user.is_active,
            "allowed_modules": list(user.allowed_modules or []) if user.role != "ADMIN" else [],
            "profile_image": user_profile_image_url(user),
        }


def user_profile_image_url(user) -> str | None:
    """Public /media path for the linked staff photo, if any."""
    try:
        staff = getattr(user, "staff_profile", None)
        if staff is None or not getattr(staff, "profile_image", None):
            return None
        name = str(getattr(staff.profile_image, "name", "") or "").strip()
        if not name:
            return None
        return f"/media/{name.lstrip('/')}"
    except Exception:
        return None


# -----------------------------
# User Serializer (for creating users)
# -----------------------------
USER_PROFILE_FIELDS = [
    "full_name",
    "cnic",
    "office_phone_1",
    "office_phone_2",
    "fax_no",
    "cell_no",
    "address",
    "designation",
    "employee_id",
    "posting_date",
    "collectorate",
    "effective_date",
    "we_boc_role",
]


class UserCreateSerializer(serializers.ModelSerializer):
    date_joined = serializers.DateTimeField(read_only=True)
    last_login = serializers.DateTimeField(read_only=True)
    can_delete = serializers.SerializerMethodField()
    profile_image = serializers.SerializerMethodField()
    allowed_modules = serializers.ListField(
        child=serializers.CharField(max_length=120),
        required=False,
        allow_empty=True,
    )

    # Plain text here: the valid values are in the central lists, not in the model's choices.
    role = serializers.CharField(max_length=30)
    location = serializers.CharField(max_length=20, required=False, allow_blank=True)

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "password",
            "role",
            "phone",
            "location",
            "is_active",
            "date_joined",
            "last_login",
            "can_delete",
            "allowed_modules",
            "profile_image",
            *USER_PROFILE_FIELDS,
        ]
        extra_kwargs = {
            "password": {"write_only": True, "required": False},
            "posting_date": {"required": False, "allow_null": True},
            "effective_date": {"required": False, "allow_null": True},
        }

    def get_can_delete(self, obj):
        request = self.context.get("request")
        actor = getattr(request, "user", None) if request else None
        if obj.role == GLOBAL_ADMIN_ROLE:
            return False
        if obj.role == LOCATION_ADMIN_ROLE:
            return bool(actor and is_global_admin(actor))
        return True

    def get_profile_image(self, obj):
        return user_profile_image_url(obj)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.role == GLOBAL_ADMIN_ROLE:
            data["allowed_modules"] = []
        else:
            data["allowed_modules"] = list(instance.allowed_modules or [])
        return data

    def validate_allowed_modules(self, value):
        return normalize_allowed_modules(value)

    def validate_role(self, value):
        if not list_options.is_valid("role", value, current=self.instance.role if self.instance else ""):
            raise serializers.ValidationError("This role is not in the list of roles.")
        return value

    def validate_location(self, value):
        current = self.instance.location if self.instance else ""
        if value and not list_options.is_valid("location", value, current=current):
            raise serializers.ValidationError("This location is not in the list of locations.")
        return value

    def validate_username(self, value):
        username = (value or "").strip()
        if not username:
            raise serializers.ValidationError("Username is required.")
        # Deleted accounts keep their username (soft delete), and the DB column is unique,
        # so a deleted name must still count as taken.
        qs = User.objects.filter(username__iexact=username)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("This username is already taken.")
        return username

    def validate_password(self, value):
        if not value:
            return value
        # settings.AUTH_PASSWORD_VALIDATORS: 8+ characters, not common, not all digits,
        # not too close to the user's name.
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError as DjangoValidationError

        try:
            validate_password(value, user=self.instance)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(list(exc.messages)) from exc
        return value

    def validate(self, attrs):
        if self.instance is None and not attrs.get("password"):
            raise serializers.ValidationError({"password": "Password is required."})
        cell = (attrs.get("cell_no") or "").strip()
        phone = (attrs.get("phone") or "").strip()
        if cell and not phone:
            attrs["phone"] = cell
        elif phone:
            attrs["phone"] = phone
            if cell:
                attrs["cell_no"] = cell
        elif self.instance is None:
            attrs["phone"] = "0000000000"
        else:
            attrs["phone"] = phone or (self.instance.phone if self.instance else "0000000000")
        if not (attrs.get("full_name") or "").strip() and self.instance is None:
            raise serializers.ValidationError({"full_name": "Name is required."})

        role = attrs.get("role") or (self.instance.role if self.instance else None)
        location = attrs.get("location", "")
        if self.instance is not None and "location" not in attrs:
            location = self.instance.location or ""

        if role == GLOBAL_ADMIN_ROLE:
            attrs["location"] = ""
            attrs["allowed_modules"] = []
        elif role == LOCATION_ADMIN_ROLE:
            if not (location or "").strip():
                raise serializers.ValidationError(
                    {"location": "Location is required for Location Administrator."}
                )

        # Changing role clears custom module grants so the new role's default sidebar applies,
        # unless Super Admin is also sending allowed_modules in the same request.
        if (
            self.instance is not None
            and "role" in attrs
            and attrs.get("role") != self.instance.role
            and "allowed_modules" not in attrs
        ):
            attrs["allowed_modules"] = []

        # A role made in Lists & Options comes with its own modules.
        if (
            role
            and (self.instance is None or role != self.instance.role)
            and not attrs.get("allowed_modules")
        ):
            modules = list_options.role_modules(role)
            if modules:
                attrs["allowed_modules"] = modules

        request = self.context.get("request")
        actor = getattr(request, "user", None) if request else None
        if actor and getattr(actor, "is_authenticated", False):
            scope = get_location_scope(actor)
            if scope:
                attrs["location"] = scope
            new_role = attrs.get("role")
            role_changing = new_role and (self.instance is None or new_role != self.instance.role)
            if (
                role_changing
                and self.instance is not None
                and self.instance.pk == actor.pk
                and not is_global_admin(actor)
            ):
                raise serializers.ValidationError({"role": "You cannot change your own role."})
            if role_changing and not location_admin_may_assign_role(actor, new_role):
                raise serializers.ValidationError(
                    {"role": "You cannot assign this role."}
                )
            if "allowed_modules" in attrs and not is_global_admin(actor):
                # Location admin / HR may still clear modules via role change above;
                # only block non-admins from explicitly setting grants.
                if attrs.get("allowed_modules"):
                    raise serializers.ValidationError(
                        {"allowed_modules": "Only Super Admin can change module permissions."}
                    )
            if (
                "allowed_modules" in attrs
                and self.instance is not None
                and (
                    self.instance.role == GLOBAL_ADMIN_ROLE
                    or attrs.get("role") == GLOBAL_ADMIN_ROLE
                )
            ):
                attrs["allowed_modules"] = []

        return attrs

    def create(self, validated_data):
        password = validated_data.pop("password")
        if "allowed_modules" in validated_data and not is_global_admin(
            getattr(self.context.get("request"), "user", None)
        ):
            validated_data.pop("allowed_modules", None)
        user = User(**validated_data)
        user.set_password(password)
        user.save()
        return user

    def update(self, instance, validated_data):
        password = validated_data.pop("password", None)
        actor = getattr(self.context.get("request"), "user", None)
        if "allowed_modules" in validated_data:
            if not is_global_admin(actor):
                validated_data.pop("allowed_modules")
            elif instance.role == GLOBAL_ADMIN_ROLE:
                validated_data["allowed_modules"] = []
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        if password:
            instance.set_password(password)
        instance.save()
        return instance

# Face vector is stored on Staff but never exposed via API (ML internal only).
_STAFF_FACE_PRIVATE_FIELDS = (
    "face_embedding",
    "face_embedding_dim",
    "face_embedding_model",
    "face_identity_label",
    "face_embedding_profile_key",
    "face_embeddings",
)


def staff_photo_urls_for(staff, request=None) -> list[str]:
    """Same-origin /media/ paths so Vite/nginx can proxy with the auth cookie."""
    from django.conf import settings

    from .staff_photos import staff_display_photo_paths

    prefix = settings.MEDIA_URL if str(settings.MEDIA_URL).endswith("/") else f"{settings.MEDIA_URL}/"
    return [f"{prefix}{path.lstrip('/')}" for path in staff_display_photo_paths(staff)]


def _apply_staff_photo_urls(data: dict, instance) -> dict:
    urls = staff_photo_urls_for(instance)
    data["staff_photo_urls"] = urls
    if urls:
        data["profile_image"] = urls[0]
    return data


# -----------------------------
# Staff Serializer (Full) – all template fields
# -----------------------------
def attendance_face_status(staff) -> dict:
    """Attendance (InsightFace ArcFace 512-d) enrollment status shown on the staff pages."""
    from recognition.services.training import min_enrollment_images
    from recognition.services.training_status import read_training_status

    required = min_enrollment_images()
    try:
        enrollment = staff.face_enrollment
    except Exception:
        enrollment = None
    photo_checks = _staff_photo_checks(staff, enrollment)
    # Training runs in the background after a save: "training" while it runs, "failed" (with
    # the reason) if it could not build the embeddings.
    job = read_training_status(staff.pk)
    error = None
    trained = bool(enrollment and enrollment.is_trained)
    photos = int(enrollment.total_images or 0) if enrollment else 0
    if job and job["state"] == "training":
        status, label = "training", "Training…"
    elif trained:
        status, label = "enrolled", "Enrolled"
    elif job and job["state"] == "failed":
        status, label, error = "failed", "Training failed", job["error"]
    elif enrollment is None:
        status, label = "not_enrolled", "Not enrolled"
    elif photos < required:
        status, label = "needs_photos", f"Needs {required - photos} more good photo{'s' if required - photos != 1 else ''}"
    else:
        status, label = "not_trained", "Photos saved, not trained"
    return {
        "status": status,
        "label": label,
        "error": error,
        "photos": photos,
        "required": required,
        "model": "InsightFace ArcFace (512-d)" if trained else None,
        "updated_at": enrollment.updated_at if enrollment else None,
        "photo_checks": photo_checks,
    }


def _staff_photo_checks(staff, enrollment) -> list[dict]:
    """One entry per staff photo, in display order: pose slot, and whether the attendance face
    could use it — with the reason when it could not ("pending" = not checked yet)."""
    from pathlib import Path

    from django.conf import settings

    from recognition.services.training import read_photo_checks
    from users.staff_photos import photo_pose, staff_photo_paths

    prefix = settings.MEDIA_URL if str(settings.MEDIA_URL).endswith("/") else f"{settings.MEDIA_URL}/"
    checks = {}
    if enrollment is not None and enrollment.dataset_folder:
        checks = read_photo_checks(Path(settings.MEDIA_ROOT) / enrollment.dataset_folder)
    out = []
    for i, path in enumerate(staff_photo_paths(staff)):
        c = checks.get(path)
        out.append({
            "index": i,
            "path": path,
            "url": f"{prefix}{path.lstrip('/')}",
            "pose": photo_pose(path),
            "status": "pending" if c is None else ("ok" if c.get("ok") else "rejected"),
            "message": "" if c is None else (c.get("message") or ""),
        })
    return out


class StaffSerializer(serializers.ModelSerializer):
    attendance_face = serializers.SerializerMethodField(read_only=True)
    user_details = serializers.SerializerMethodField(read_only=True)
    national_id = serializers.SerializerMethodField(read_only=True)
    staff_photo_urls = serializers.SerializerMethodField(read_only=True)
    mobile_app_installed = serializers.SerializerMethodField(read_only=True)
    mobile_logged_in = serializers.SerializerMethodField(read_only=True)

    def get_mobile_app_installed(self, obj):
        return _staff_mobile_flag(obj, "mobile_app_installed")

    def get_mobile_logged_in(self, obj):
        return _staff_mobile_flag(obj, "mobile_logged_in", logged_in=True)

    def get_attendance_face(self, obj):
        return attendance_face_status(obj)

    class Meta:
        model = Staff
        fields = "__all__"
        read_only_fields = ["created_at", "staff_photos", *_STAFF_FACE_PRIVATE_FIELDS]

    def get_staff_photo_urls(self, obj):
        return staff_photo_urls_for(obj)

    def get_national_id(self, obj):
        return getattr(obj, "national_id", None) or obj.cnic

    def get_user_details(self, obj):
        if obj.user:
            return {
                "id": obj.user.id,
                "username": obj.user.username,
                "email": obj.user.email,
                "role": obj.user.role,
                "phone": obj.user.phone,
                "is_active": obj.user.is_active,
            }
        return None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        _apply_staff_photo_urls(data, instance)
        for key in _STAFF_FACE_PRIVATE_FIELDS:
            data.pop(key, None)
        return data


# -----------------------------
# Staff Create Serializer
# Accepts full HR template payload; maps first_name+last_name -> full_name, national_id -> cnic, etc.
# -----------------------------
class AssignedLocationMixin:
    """location_code = the server a staff member belongs to (Stage 4): set only by the HQ Super Admin."""

    def validate_location_code(self, value):
        from city_sync.downlink import location_choices
        from city_sync.identity import is_hq

        code = (value or "").strip().upper()
        current = (getattr(self.instance, "location_code", "") or "").upper() if self.instance else ""
        if code == current:
            return getattr(self.instance, "location_code", "") if self.instance else code
        request = self.context.get("request")
        if not is_hq() or request is None or not is_global_admin(request.user):
            raise serializers.ValidationError("Only the Super Admin at the head office can change the location.")
        if code and code not in location_choices():
            raise serializers.ValidationError("Unknown location. Add it in Locations & Sync first.")
        return code


class StaffCreateSerializer(AssignedLocationMixin, serializers.ModelSerializer):
    """Create staff. Only full_name is required; address and all other fields are optional."""

    first_name = serializers.CharField(required=False, allow_blank=True, allow_null=True, write_only=True)
    last_name = serializers.CharField(required=False, allow_blank=True, allow_null=True, write_only=True)
    national_id = serializers.CharField(required=False, allow_blank=True, allow_null=True, write_only=True)
    street_address = serializers.CharField(required=False, allow_blank=True, allow_null=True, write_only=True)
    emergency_contact_phone = serializers.CharField(required=False, allow_blank=True, allow_null=True, write_only=True)
    emergency_contact_name = serializers.CharField(required=False, allow_blank=True, allow_null=True, write_only=True)
    date_of_joining = serializers.DateField(required=False, allow_null=True, write_only=True)

    class Meta:
        model = Staff
        fields = [
            # "id" is returned so the frontend can call /api/staff/<id>/create_user/ right after create.
            "id",
            "user", "full_name", "father_name", "first_name", "last_name", "cnic", "national_id",
            "date_of_birth", "gender", "marital_status", "blood_group", "profile_image",
            "email", "phone_primary", "phone_alternate", "address", "street_address",
            "city", "state", "country", "postal_code",
            "employee_id",
            "personal_number",
            "bps",
            "qualification",
            "current_posting",
            "collector_name",
            "assigned_system",
            "transferred_from",
            "transferred_to",
            "designation",
            "department",
            "branch_location",
            "manager",
            "employment_type", "joining_date", "probation_end_date",
            "work_shift_start", "work_shift_end", "job_status",
            "salary", "bank_account", "iban", "salary_type", "tax_id", "allowances",
            "role_access_level", "system_permissions",
            "emergency_contact", "emergency_contact_name", "emergency_contact_relationship",
            "emergency_contact_phone", "emergency_contact_address",
            "resume_file", "joining_letter_file", "contract_file", "id_proof_file",
            "tax_form_file", "certificates_file", "background_check_status",
            "skills_competencies", "languages_known", "performance_rating",
            "last_appraisal_date", "leave_balance", "notes", "created_at",
            "date_of_joining", "record_source", "location_code",
        ]
        read_only_fields = ["created_at"]
        extra_kwargs = {
            "user": {"read_only": True},
            "full_name": {"required": False, "allow_blank": True},
            "cnic": {"required": False, "allow_null": True, "allow_blank": True},
            "address": {"required": False, "allow_null": True, "allow_blank": True},
            "city": {"required": False, "allow_null": True, "allow_blank": True},
            "state": {"required": False, "allow_null": True, "allow_blank": True},
            "country": {"required": False, "allow_null": True, "allow_blank": True},
            "postal_code": {"required": False, "allow_null": True, "allow_blank": True},
            "emergency_contact": {"required": False, "allow_null": True, "allow_blank": True},
            "joining_date": {"required": False, "allow_null": True},
            "date_of_birth": {"required": False, "allow_null": True},
            "department": {"required": False, "allow_null": True, "allow_blank": True},
            "designation": {"required": False, "allow_null": True, "allow_blank": True},
            "email": {"required": False, "allow_null": True, "allow_blank": True},
            "phone_primary": {"required": False, "allow_null": True, "allow_blank": True},
        }

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["national_id"] = getattr(instance, "national_id", None) or instance.cnic
        _apply_staff_photo_urls(data, instance)
        for key in ("first_name", "last_name", "street_address", "emergency_contact_phone", "emergency_contact_name", "date_of_joining"):
            data.pop(key, None)
        for key in _STAFF_FACE_PRIVATE_FIELDS:
            data.pop(key, None)
        return data

    def validate(self, data):
        initial = self.initial_data

        # Only employee name is compulsory.
        full_name = data.get("full_name")
        if not full_name:
            first = (initial.get("first_name") or data.get("first_name") or "").strip()
            last = (initial.get("last_name") or data.get("last_name") or "").strip()
            full_name = f"{first} {last}".strip() or initial.get("full_name")
        if not full_name or not str(full_name).strip():
            raise serializers.ValidationError(
                {"full_name": "Employee name is required."}
            )
        data["full_name"] = str(full_name).strip()[:150]
        data["first_name"] = (initial.get("first_name") or data.get("first_name") or "").strip()[:80] or None
        data["last_name"] = (initial.get("last_name") or data.get("last_name") or "").strip()[:80] or None

        # Address is optional — never require street_address / city / state / country.
        address = data.get("address") or initial.get("street_address") or initial.get("address")
        if not address:
            parts = [initial.get("city"), initial.get("state"), initial.get("country"), initial.get("postal_code")]
            address = ", ".join(str(p).strip() for p in parts if p)
        data["address"] = (str(address).strip()[:5000] if address else None) or None

        ec = (
            data.get("emergency_contact")
            or initial.get("emergency_contact_phone") or data.get("emergency_contact_phone")
            or initial.get("emergency_contact_name") or data.get("emergency_contact_name")
            or initial.get("emergency_contact")
        )
        data["emergency_contact"] = str(ec).strip()[:100] if ec else None

        national_id_val = initial.get("national_id") or data.get("national_id") or data.get("cnic")
        if national_id_val and str(national_id_val).strip():
            cnic_clean = "".join(c for c in str(national_id_val) if c.isdigit())[:15]
            data["cnic"] = cnic_clean or str(national_id_val).strip()[:15]
            qs = Staff.objects.filter(cnic=data["cnic"])
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError({"national_id": "Staff with this National ID already exists."})
            data["national_id"] = str(national_id_val).strip()[:30]
        else:
            data["cnic"] = None
            data["national_id"] = None

        doj = initial.get("date_of_joining") or data.get("date_of_joining")
        if doj:
            data["joining_date"] = doj
        elif not data.get("joining_date"):
            data["joining_date"] = None

        data["department"] = (str(data.get("department") or initial.get("department") or "").strip()[:100] or None)
        data["designation"] = (str(data.get("designation") or initial.get("designation") or "").strip()[:100] or None)

        data.setdefault("record_source", Staff.RECORD_SOURCE_DATABASE)

        personal_number = str(initial.get("personal_number") or data.get("personal_number") or "").strip()
        if personal_number:
            data["personal_number"] = personal_number[:50]

        father_name = str(initial.get("father_name") or data.get("father_name") or "").strip()
        data["father_name"] = father_name[:150] or None

        for key in ("street_address", "emergency_contact_phone", "emergency_contact_name", "date_of_joining"):
            data.pop(key, None)

        return data


# -----------------------------
# Staff Update Serializer
# -----------------------------
class StaffUpdateSerializer(AssignedLocationMixin, serializers.ModelSerializer):
    national_id = serializers.CharField(source="cnic", read_only=True)

    class Meta:
        model = Staff
        fields = "__all__"
        # The login link changes only through link_user / unlink_user / create_user,
        # which check scope and account rank; a plain PATCH must not re-point it.
        read_only_fields = ["created_at", "cnic", "user", "staff_photos", *_STAFF_FACE_PRIVATE_FIELDS]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        _apply_staff_photo_urls(data, instance)
        for key in _STAFF_FACE_PRIVATE_FIELDS:
            data.pop(key, None)
        return data


# -----------------------------
# Staff List Serializer (Lightweight – only fields that exist in original schema so list works before/after migration)
# -----------------------------
def _staff_mobile_flag(obj, attr: str, *, logged_in: bool = False) -> bool:
    if hasattr(obj, attr):
        return bool(getattr(obj, attr))
    user_id = getattr(obj, "user_id", None)
    if not user_id:
        return False
    from logs.models import MobileAccessSession, MobileDevice

    if logged_in:
        return MobileAccessSession.objects.filter(
            user_id=user_id, status=MobileAccessSession.STATUS_ACTIVE
        ).exists()
    return MobileDevice.objects.filter(user_id=user_id, is_revoked=False, is_active=True).exists()


class StaffListSerializer(serializers.ModelSerializer):
    national_id = serializers.SerializerMethodField(read_only=True)
    face_enrolled = serializers.SerializerMethodField(read_only=True)
    attendance_face = serializers.SerializerMethodField(read_only=True)
    staff_photo_urls = serializers.SerializerMethodField(read_only=True)
    mobile_app_installed = serializers.SerializerMethodField(read_only=True)
    mobile_logged_in = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Staff
        fields = [
            "id",
            "full_name",
            "father_name",
            "cnic",
            "national_id",
            "designation",
            "department",
            "emergency_contact",
            "profile_image",
            "staff_photos",
            "staff_photo_urls",
            "face_enrolled",
            "attendance_face",
            "user",
            "employee_id",
            "personal_number",
            "phone_primary",
            "joining_date",
            "branch_location",
            "bps",
            "qualification",
            "current_posting",
            "collector_name",
            "assigned_system",
            "transferred_from",
            "transferred_to",
            "employment_type",
            "job_status",
            "record_source",
            "mobile_app_installed",
            "mobile_logged_in",
            "location_code",
        ]

    def get_mobile_app_installed(self, obj):
        return _staff_mobile_flag(obj, "mobile_app_installed")

    def get_mobile_logged_in(self, obj):
        return _staff_mobile_flag(obj, "mobile_logged_in", logged_in=True)

    def get_national_id(self, obj):
        # Prefer model field if present (after migration), else cnic
        try:
            return getattr(obj, "national_id", None) or obj.cnic
        except Exception:
            return obj.cnic

    def get_staff_photo_urls(self, obj):
        return staff_photo_urls_for(obj)

    def get_attendance_face(self, obj):
        return attendance_face_status(obj)

    def get_face_enrolled(self, obj):
        embeddings = getattr(obj, "face_embeddings", None)
        if isinstance(embeddings, list) and embeddings:
            return True
        if not obj.profile_image:
            return False
        emb = obj.face_embedding
        return isinstance(emb, list) and len(emb) > 0

    def to_representation(self, instance):
        data = super().to_representation(instance)
        _apply_staff_photo_urls(data, instance)
        return data


# -----------------------------
# Link User to Staff Serializer
# -----------------------------
class LinkUserToStaffSerializer(serializers.Serializer):
    user_id = serializers.IntegerField()

    def validate_user_id(self, value):
        from .permissions import may_manage_account

        user = User.objects.filter(id=value, is_deleted=False).first()
        request = self.context.get("request")
        actor = getattr(request, "user", None) if request else None
        scope = get_location_scope(actor) if actor is not None else None
        if user is None or (scope and (user.location or "") != scope):
            raise serializers.ValidationError("User not found.")
        if actor is not None and not may_manage_account(actor, user):
            raise serializers.ValidationError("You cannot link this account.")
        if hasattr(user, "staff_profile"):
            raise serializers.ValidationError("This user is already linked to a staff member.")
        return value


def staff_in_actor_scope(actor, staff) -> bool:
    from .permissions import staff_in_scope

    return staff_in_scope(actor, staff)


# -----------------------------
# Attendance Serializers
# -----------------------------
class AttendanceSerializer(serializers.ModelSerializer):
    username = serializers.SerializerMethodField(read_only=True)
    staff_name = serializers.SerializerMethodField(read_only=True)
    employee_id = serializers.SerializerMethodField(read_only=True)
    department = serializers.SerializerMethodField(read_only=True)
    staff_photo = serializers.SerializerMethodField(read_only=True)
    last_seen_at = serializers.SerializerMethodField(read_only=True)
    last_seen_camera = serializers.SerializerMethodField(read_only=True)
    last_seen_image = serializers.SerializerMethodField(read_only=True)
    last_seen_source = serializers.SerializerMethodField(read_only=True)
    last_seen_premises = serializers.SerializerMethodField(read_only=True)
    last_seen_premises_label = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Attendance
        fields = [
            "id",
            "user",
            "staff",
            "username",
            "staff_name",
            "employee_id",
            "department",
            "date",
            "check_in",
            "check_out",
            "status",
            "check_in_confidence",
            "check_out_confidence",
            "source",
            "notes",
            "image",
            "check_out_image",
            "staff_photo",
            "last_seen_at",
            "last_seen_camera",
            "last_seen_image",
            "last_seen_source",
            "last_seen_premises",
            "last_seen_premises_label",
            "video",
            "location_code",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["location_code"]

    def _actor(self):
        request = self.context.get("request")
        return getattr(request, "user", None) if request else None

    def validate_user(self, value):
        actor = self._actor()
        scope = get_location_scope(actor) if actor is not None else None
        if value is not None and scope and (value.location or "") != scope:
            raise serializers.ValidationError("User not found.")
        return value

    def validate_staff(self, value):
        actor = self._actor()
        if value is not None and actor is not None and not staff_in_actor_scope(actor, value):
            raise serializers.ValidationError("Staff not found.")
        return value

    def get_username(self, obj):
        if obj.user_id:
            return obj.user.username
        if obj.staff_id and obj.staff.user_id:
            return obj.staff.user.username
        return None

    def get_staff_name(self, obj):
        if obj.staff_id:
            return obj.staff.full_name
        if obj.user_id and hasattr(obj.user, "staff_profile"):
            return obj.user.staff_profile.full_name
        return None

    def get_employee_id(self, obj):
        if obj.staff_id:
            return obj.staff.employee_id
        if obj.user_id and hasattr(obj.user, "staff_profile"):
            return obj.user.staff_profile.employee_id
        return None

    def get_department(self, obj):
        if obj.staff_id:
            return obj.staff.department
        if obj.user_id and hasattr(obj.user, "staff_profile"):
            return obj.user.staff_profile.department
        return None

    def get_staff_photo(self, obj):
        """Front photo on file, for a check-in that came from an access control."""
        if getattr(obj, "source", "") != "access":
            return None
        staff = obj.staff if obj.staff_id else None
        if staff is None and obj.user_id and hasattr(obj.user, "staff_profile"):
            staff = obj.user.staff_profile
        if staff is None:
            return None
        urls = staff_photo_urls_for(staff)
        if not urls:
            return None
        return next((url for url in urls if "__front" in url.lower()), urls[0])

    def _last_seen(self, obj):
        cached = self.context.get("last_sightings")
        if isinstance(cached, dict) and obj.pk in cached:
            return cached[obj.pk]
        from users.attendance_day import last_sighting_for_record

        return last_sighting_for_record(obj)

    def get_last_seen_at(self, obj):
        row = self._last_seen(obj)
        return row.get("at") if row else None

    def get_last_seen_camera(self, obj):
        row = self._last_seen(obj)
        return row.get("camera") if row else None

    def get_last_seen_image(self, obj):
        row = self._last_seen(obj)
        return row.get("image") if row else None

    def get_last_seen_source(self, obj):
        row = self._last_seen(obj)
        return row.get("source") if row else None

    def get_last_seen_premises(self, obj):
        row = self._last_seen(obj)
        return row.get("premises") if row else None

    def get_last_seen_premises_label(self, obj):
        row = self._last_seen(obj)
        return row.get("premises_label") if row else None


# -----------------------------
# Leave Serializers (government-aligned)
# -----------------------------
class LeaveTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeaveType
        fields = ["id", "name", "code", "max_days_per_year", "requires_approval", "is_paid", "is_active", "created_at"]


class LeaveRequestSerializer(serializers.ModelSerializer):
    staff_name = serializers.CharField(source="staff.full_name", read_only=True)
    leave_type_name = serializers.CharField(source="leave_type.name", read_only=True)
    leave_type_code = serializers.CharField(source="leave_type.code", read_only=True)

    class Meta:
        model = LeaveRequest
        fields = [
            "id", "staff", "staff_name", "leave_type", "leave_type_name", "leave_type_code",
            "from_date", "to_date", "days", "reason", "status",
            "approved_by", "approved_at", "rejection_reason",
            "created_at", "updated_at", "location_code",
        ]
        # Status moves only through the approve / reject actions (which forbid self-approval).
        read_only_fields = ["status", "approved_by", "approved_at", "rejection_reason", "location_code"]

    def validate_staff(self, value):
        request = self.context.get("request")
        actor = getattr(request, "user", None) if request else None
        if value is not None and actor is not None and not staff_in_actor_scope(actor, value):
            raise serializers.ValidationError("Staff not found.")
        return value


class LeaveRequestCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeaveRequest
        fields = ["staff", "leave_type", "from_date", "to_date", "days", "reason"]

    def validate_staff(self, value):
        request = self.context.get("request")
        actor = getattr(request, "user", None) if request else None
        if value is not None and actor is not None and not staff_in_actor_scope(actor, value):
            raise serializers.ValidationError("Staff not found.")
        return value


# -----------------------------
# Payroll Serializers (government-aligned)
# -----------------------------
class PayrollEntrySerializer(serializers.ModelSerializer):
    staff_name = serializers.CharField(source="staff.full_name", read_only=True)
    employee_id = serializers.CharField(source="staff.employee_id", read_only=True)
    # Server the staff member belongs to (Locations & Sync).
    location_code = serializers.CharField(source="staff.location_code", read_only=True)

    class Meta:
        model = PayrollEntry
        fields = [
            "id", "run", "staff", "staff_name", "employee_id", "location_code",
            "basic_salary", "allowances", "gross_salary",
            "income_tax", "eobi_or_sss", "other_deductions", "net_salary",
            "created_at",
        ]


# Status only moves forward through the API: DRAFT → PROCESSED happens in process_run,
# PROCESSED → LOCKED may be set here; nothing ever goes back.
_PAYROLL_STATUS_STEPS = {"DRAFT": {"DRAFT"}, "PROCESSED": {"PROCESSED", "LOCKED"}, "LOCKED": {"LOCKED"}}


class PayrollRunSerializer(serializers.ModelSerializer):
    entries = serializers.SerializerMethodField()
    entries_count = serializers.SerializerMethodField()

    class Meta:
        model = PayrollRun
        fields = [
            "id", "period_label", "period_start", "period_end", "status",
            "total_gross", "total_net", "employee_count",
            "created_by", "created_at", "processed_at",
            "entries", "entries_count",
        ]
        read_only_fields = [
            "total_gross", "total_net", "employee_count", "created_by", "created_at", "processed_at",
        ]

    def _scoped_entries(self, obj):
        from .permissions import staff_location_q

        qs = obj.entries.select_related("staff")
        request = self.context.get("request")
        scope = get_location_scope(getattr(request, "user", None)) if request else None
        if scope:
            qs = qs.filter(staff_location_q(scope, prefix="staff__"))
        return qs

    def get_entries(self, obj):
        return PayrollEntrySerializer(self._scoped_entries(obj), many=True).data

    def get_entries_count(self, obj):
        return self._scoped_entries(obj).count()

    def validate_status(self, value):
        current = (self.instance.status if self.instance else "DRAFT") or "DRAFT"
        if value not in _PAYROLL_STATUS_STEPS.get(current, {current}):
            raise serializers.ValidationError(f"A {current} payroll run cannot be moved to {value}.")
        return value

    def validate(self, attrs):
        if self.instance is not None and self.instance.status == "LOCKED":
            changed = {k for k, v in attrs.items() if getattr(self.instance, k) != v}
            if changed:
                raise serializers.ValidationError("A locked payroll run cannot be changed.")
        if self.instance is not None and self.instance.status == "PROCESSED":
            period = {"period_label", "period_start", "period_end"}
            if any(k in attrs and getattr(self.instance, k) != attrs[k] for k in period):
                raise serializers.ValidationError("The period of a processed payroll run cannot be changed.")
        return attrs


class PayrollRunCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = PayrollRun
        fields = ["period_label", "period_start", "period_end"]

