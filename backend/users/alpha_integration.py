"""Read-only employee export for the Alpha AI Tracker.

Alpha keeps its own database and pulls this list on a timer. CIIS is the master record for
employees: Alpha creates, updates and deactivates its copy from what this endpoint returns.
Nothing here writes to CIIS, and Alpha never connects to the CIIS database.

Auth: one shared key in ALPHA_INTEGRATION_API_KEY (backend/.env), sent by Alpha as
``Authorization: Bearer <key>`` or ``X-Alpha-Integration-Key: <key>``. Empty key = endpoint off.
This key is separate from the city-sync keys so it can only read this export.
"""

from __future__ import annotations

import hmac

from django.conf import settings
from django.utils import timezone
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed, NotFound
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Staff


class AlphaIntegrationPrincipal:
    is_authenticated = True
    pk = "alpha-integration"


class AlphaIntegrationKeyAuthentication(BaseAuthentication):
    def authenticate(self, request):
        expected = (getattr(settings, "ALPHA_INTEGRATION_API_KEY", "") or "").strip()
        if not expected:
            # Integration switched off: answer 404 so the endpoint is not discoverable.
            raise NotFound()
        auth = request.META.get("HTTP_AUTHORIZATION", "")
        raw = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        raw = raw or (request.META.get("HTTP_X_ALPHA_INTEGRATION_KEY") or "").strip()
        if not raw or not hmac.compare_digest(raw.encode(), expected.encode()):
            raise AuthenticationFailed("Invalid integration key")
        return (AlphaIntegrationPrincipal(), raw)

    def authenticate_header(self, request):
        return "Bearer"


class IsAlphaIntegration(BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.user, AlphaIntegrationPrincipal)


class AlphaEmployeeExportView(APIView):
    """GET /api/integration/alpha/employees/

    Full snapshot of every staff record, deleted ones included (``active: false``), so Alpha
    can deactivate its copy. Staff has no updated-at column, so a full snapshot is the
    reliable way to pick up every change; the list is small enough for that.
    """

    authentication_classes = [AlphaIntegrationKeyAuthentication]
    permission_classes = [IsAlphaIntegration]
    throttle_classes = []

    def get(self, request):
        rows = (
            Staff.objects.all()
            .order_by("id")
            .values(
                "id", "entity_id", "employee_id", "full_name", "first_name", "last_name",
                "email", "department", "designation", "job_status", "is_deleted", "version",
            )
        )
        employees = []
        for r in rows:
            name = (r["full_name"] or "").strip() or " ".join(
                p for p in ((r["first_name"] or "").strip(), (r["last_name"] or "").strip()) if p
            )
            employees.append({
                "sourceId": str(r["id"]),
                "entityId": str(r["entity_id"]) if r["entity_id"] else None,
                "employeeId": (r["employee_id"] or "").strip() or None,
                "name": name,
                "email": (r["email"] or "").strip().lower(),
                "department": (r["department"] or "").strip(),
                "designation": (r["designation"] or "").strip(),
                "jobStatus": (r["job_status"] or "").strip(),
                "active": not r["is_deleted"],
                "version": r["version"],
            })
        return Response({
            "source": "ciis",
            "generatedAt": timezone.now().isoformat(),
            "count": len(employees),
            "employees": employees,
        })


# ── Faces ──────────────────────────────────────────────────────────────────────────────
# Alpha copies each person's face enrollment into its own database so the person can unlock
# their PC and be marked present by Alpha's attendance cameras without enrolling again.
# Both systems use InsightFace buffalo_l (SCRFD det_10g + ArcFace w600k_r50, same alignment
# and normalisation), so these embeddings are used by Alpha as they are.
#
# Source: identity.FaceGalleryEntry rows with model insightface_buffalo_l, source=enrollment,
# is_active — one L2-normalised 512-d vector per enrollment photo, rebuilt by CIIS every time
# the person is (re)trained. Each row's image_path is the exact photo that vector came from.

ALPHA_FACE_MODEL = "insightface_buffalo_l"


def _alpha_face_entries():
    from identity.models import FaceGalleryEntry, GallerySource

    return FaceGalleryEntry.objects.filter(
        model_name=ALPHA_FACE_MODEL,
        source=GallerySource.ENROLLMENT,
        is_active=True,
        staff__is_deleted=False,
    ).exclude(image_path="")


class AlphaFaceExportView(APIView):
    """GET /api/integration/alpha/faces/ — every active staff member's enrollment embeddings.

    Photos are fetched one by one from AlphaFaceImageView (keeps this response small).
    """

    authentication_classes = [AlphaIntegrationKeyAuthentication]
    permission_classes = [IsAlphaIntegration]
    throttle_classes = []

    def get(self, request):
        people: dict[int, list] = {}
        rows = _alpha_face_entries().order_by("staff_id", "id").values(
            "id", "staff_id", "model_name", "embedding", "quality_score", "image_path"
        )
        for r in rows:
            emb = r["embedding"]
            if not isinstance(emb, list) or len(emb) != 512:
                continue
            people.setdefault(r["staff_id"], []).append({
                "id": r["id"],
                "model": r["model_name"],
                "embedding": emb,
                "quality": r["quality_score"],
            })
        return Response({
            "source": "ciis",
            "model": ALPHA_FACE_MODEL,
            "generatedAt": timezone.now().isoformat(),
            "people": [{"sourceId": str(sid), "entries": entries} for sid, entries in people.items()],
        })


class AlphaFaceImageView(APIView):
    """GET /api/integration/alpha/faces/<entry_id>/image/ — the photo behind one face entry."""

    authentication_classes = [AlphaIntegrationKeyAuthentication]
    permission_classes = [IsAlphaIntegration]
    throttle_classes = []

    def get(self, request, entry_id: int):
        import mimetypes
        from pathlib import Path

        from django.http import FileResponse

        entry = _alpha_face_entries().filter(pk=entry_id).values("image_path").first()
        if not entry:
            raise NotFound()
        root = Path(settings.MEDIA_ROOT).resolve()
        path = (root / entry["image_path"]).resolve()
        if root not in path.parents or not path.is_file():
            raise NotFound()
        ctype = mimetypes.guess_type(path.name)[0] or "image/jpeg"
        return FileResponse(open(path, "rb"), content_type=ctype)
