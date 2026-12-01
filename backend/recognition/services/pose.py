"""Head pose from InsightFace results, shared by CCTV quality gates and enrollment coverage."""

from __future__ import annotations

import numpy as np

FRONT_YAW_DEG = 12.0


def face_yaw_pitch(face) -> tuple[float, float]:
    """Signed yaw/pitch in degrees: 3D landmark pose when buffalo_l gives one, else a 5-point yaw estimate."""
    pose = getattr(face, "pose", None)
    if pose is not None and len(pose) >= 2:
        return float(pose[1]), float(pose[0])
    kps = getattr(face, "kps", None)
    if kps is None or len(kps) < 3:
        return 0.0, 0.0
    left_eye, right_eye, nose = (np.asarray(p, dtype=np.float32) for p in kps[:3])
    eye_dist = float(np.linalg.norm(right_eye - left_eye))
    if eye_dist < 1.0:
        return 90.0, 0.0
    offset = (float(nose[0]) - (float(left_eye[0]) + float(right_eye[0])) / 2.0) / eye_dist
    # Nose drifts ~0.35 eye-widths off centre at ~30° yaw.
    return offset * 85.0, 0.0


def yaw_bucket(yaw: float) -> str:
    """front / side_a / side_b. Sides are not called left/right: webcam previews are often mirrored."""
    if abs(yaw) < FRONT_YAW_DEG:
        return "front"
    return "side_a" if yaw > 0 else "side_b"


# ── Guided staff photos (Add / Edit Staff) ─────────────────────────────────────────────
# Eight labelled shots per person. Left/right and up/down are checked by how far the head is
# turned or tilted, not by direction: webcam previews are often mirrored, so the sign of yaw
# cannot tell the person's left from their right. All angles stay inside the enrollment limits
# (face_engine.ENROLL_MAX_YAW_DEG / ENROLL_MAX_PITCH_DEG), so an accepted shot is also usable
# for the attendance face.
STAFF_PHOTO_POSES = (
    "front", "left_slight", "left", "right_slight", "right", "up", "down", "front_return",
)


def check_staff_pose(pose: str, yaw: float, pitch: float) -> tuple[bool, str]:
    """Does a photo's head angle match the pose slot it was taken for? Returns (ok, reason)."""
    ay, ap = abs(yaw), abs(pitch)
    if pose in ("front", "front_return"):
        if ay > 12 or ap > 15:
            return False, "Not facing the camera. Look straight at the camera"
        return True, ""
    if pose in ("left_slight", "right_slight"):
        if ap > 20:
            return False, "Keep your chin level while turning"
        if ay < 8:
            return False, "Turn your head a little to the side"
        if ay > 25:
            return False, "Turned too far for a slight turn. Turn back a little"
        return True, ""
    if pose in ("left", "right"):
        if ap > 20:
            return False, "Keep your chin level while turning"
        if ay < 20:
            return False, "Turn your head further to the side"
        return True, ""
    if pose in ("up", "down"):
        if ay > 15:
            return False, "Keep your face toward the camera while tilting"
        if ap < 8:
            return False, "Tilt your chin {} a little more".format("up" if pose == "up" else "down")
        return True, ""
    return True, ""  # unlabelled photo: quality check only
