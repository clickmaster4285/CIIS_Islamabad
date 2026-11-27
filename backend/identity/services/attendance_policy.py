"""Human review of identity decisions, per-employee identity profiles and readiness.

Attendance itself is decided in one place — ``users.attendance_service.AttendanceDecisionEngine``
(webcam / selfie via ``recognition``, CCTV via ``recognition.services.cctv_worker``). An approved
decision here can mark attendance at the original time through that same engine and adds the
confirmed face to the staff gallery, which every matcher uses.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from identity.models import (
    IdentityDecision,
    IdentityProfile,
    RecognitionMode,
    ReviewStatus,
)

logger = logging.getLogger(__name__)


def default_mode() -> str:
    mode = str(getattr(settings, "IDENTITY_DEFAULT_RECOGNITION_MODE", RecognitionMode.ASSISTED)).lower()
    return mode if mode in RecognitionMode.values else RecognitionMode.ASSISTED


def get_profile(staff) -> IdentityProfile:
    profile, _ = IdentityProfile.objects.get_or_create(
        staff=staff, defaults={"recognition_mode": default_mode()}
    )
    return profile


# ── human review ─────────────────────────────────────────────────────────


def approve_decision(
    decision: IdentityDecision,
    *,
    user,
    staff=None,
    mark_attendance: bool | None = None,
    add_to_gallery: bool = True,
    note: str = "",
) -> dict:
    """Human confirms who this is. Optionally marks attendance at the original time,
    adds the live face to the employee's gallery (the learning loop) and links the
    journey person to the employee.

    ``mark_attendance`` defaults to True except for journey sightings, which come
    from any camera, not attendance cameras."""
    from identity.services.gallery import INSIGHTFACE_MODEL, add_live_entry
    from users.attendance_service import AttendanceDecisionEngine
    from users.models import Attendance

    staff = staff or decision.staff
    if staff is None:
        raise ValueError("Choose which employee this is.")

    if mark_attendance is None:
        mark_attendance = decision.source not in ("journey", "cluster")
    result: dict = {"attendance": None, "gallery": None, "journey": None}
    with transaction.atomic():
        corrected = decision.staff_id is not None and decision.staff_id != staff.pk
        if corrected:
            IdentityProfile.objects.filter(staff_id=decision.staff_id).update(
                rejected_matches=F("rejected_matches") + 1
            )
        get_profile(staff)
        IdentityProfile.objects.filter(staff=staff).update(confirmed_matches=F("confirmed_matches") + 1)

        if mark_attendance:
            when = decision.created_at
            existing = (
                Attendance.objects.filter(date=timezone.localdate(when))
                .filter(**({"user": staff.user} if staff.user_id else {"staff": staff}))
                .first()
            )
            covered = (
                existing is not None
                and existing.check_in is not None
                and existing.check_in <= when
                and existing.check_out is not None
                and when <= existing.check_out
            )
            if covered:
                result["attendance"] = {"action": "already_covered", "record_id": existing.pk}
            else:
                att_source = Attendance.SOURCE_WEBCAM if decision.source == "webcam" else Attendance.SOURCE_CCTV
                outcome = AttendanceDecisionEngine.process_recognition(
                    staff=staff, confidence=decision.face_similarity, source=att_source, now=when
                )
                rec = outcome["record"]
                result["attendance"] = {"action": outcome["action"], "record_id": rec.pk if rec else None}
                decision.attendance_action = outcome["action"]
                decision.attendance_id = rec.pk if rec else None

        if decision.source == "cluster":
            from identity.services.clustering import approve_cluster

            result["journey"] = approve_cluster(decision, staff=staff, user=user, add_to_gallery=add_to_gallery)
            add_to_gallery = False  # approve_cluster learned from the cluster's own observations
        elif decision.journey_person_id:
            from person_journey.services import merge_person_to_staff

            linked = merge_person_to_staff(
                decision.journey_person,
                staff,
                match_score=decision.face_similarity,
                reason=f"approved by {getattr(user, 'username', 'reviewer')}",
            )
            result["journey"] = {"person_code": linked.code, "person_uuid": str(linked.uuid)}

        decision.staff = staff
        decision.review_status = ReviewStatus.APPROVED
        decision.reviewed_by = user
        decision.reviewed_at = timezone.now()
        decision.review_note = note
        decision.save()

    if add_to_gallery and decision.probe_embedding:
        entry, message = add_live_entry(
            staff=staff,
            embedding=decision.probe_embedding,
            quality=(decision.factors or {}).get("quality_detail") or {"score": decision.face_quality},
            camera=decision.camera,
            image_path=decision.snapshot_path,
            decision=decision,
            approved_by=user,
            model_name=decision.model_name or INSIGHTFACE_MODEL,
        )
        result["gallery"] = {"added": entry is not None, "entry_id": entry.pk if entry else None, "message": message}
    return result


def reject_decision(decision: IdentityDecision, *, user, note: str = "") -> None:
    if decision.source == "cluster":
        from identity.services.clustering import reject_cluster_candidate

        reject_cluster_candidate(decision)
    if decision.staff_id:
        IdentityProfile.objects.filter(staff_id=decision.staff_id).update(
            rejected_matches=F("rejected_matches") + 1
        )
    decision.review_status = ReviewStatus.REJECTED
    decision.reviewed_by = user
    decision.reviewed_at = timezone.now()
    decision.review_note = note
    decision.save(update_fields=["review_status", "reviewed_by", "reviewed_at", "review_note"])


def automatic_readiness(profile: IdentityProfile, gallery_size: int) -> dict:
    """Recommend (never switch) automatic mode."""
    need_gallery = int(getattr(settings, "IDENTITY_AUTO_MIN_GALLERY", 8))
    need_confirmed = int(getattr(settings, "IDENTITY_AUTO_MIN_CONFIRMED", 10))
    max_reject_rate = float(getattr(settings, "IDENTITY_AUTO_MAX_REJECT_RATE", 0.05))
    reviewed = profile.confirmed_matches + profile.rejected_matches
    reject_rate = profile.rejected_matches / reviewed if reviewed else 0.0
    checks = {
        "gallery_size": {"value": gallery_size, "required": need_gallery, "ok": gallery_size >= need_gallery},
        "confirmed_matches": {
            "value": profile.confirmed_matches,
            "required": need_confirmed,
            "ok": profile.confirmed_matches >= need_confirmed,
        },
        "reject_rate": {
            "value": round(reject_rate, 3),
            "max": max_reject_rate,
            "ok": reject_rate <= max_reject_rate,
        },
    }
    return {"ready": all(c["ok"] for c in checks.values()), "checks": checks}
