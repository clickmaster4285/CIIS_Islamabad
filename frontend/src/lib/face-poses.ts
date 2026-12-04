/**
 * Guided staff photos for attendance face recognition: 8 poses, each photo checked by the
 * server the moment it is taken (POST /api/recognition/check-photo/).
 *
 * Pose ids match backend recognition/services/pose.py STAFF_PHOTO_POSES. The pose travels with
 * the file name ("pose-<id>.jpg"); the backend stores it as "staff/<uuid>__<id>.jpg".
 */
import { API_BASE_URL, getAuthHeadersFormData } from "@/lib/api"

export const FACE_POSES = [
  { id: "front", short: "Front", label: "Front", hint: "Look straight at the camera, sit 50–70 cm away." },
  { id: "left_slight", short: "Slight left", label: "Slight left", hint: "Turn your head slightly to your left." },
  { id: "left", short: "Left", label: "Left", hint: "Turn your head further to your left (not a full side profile)." },
  { id: "right_slight", short: "Slight right", label: "Slight right", hint: "Turn your head slightly to your right." },
  { id: "right", short: "Right", label: "Right", hint: "Turn your head further to your right (not a full side profile)." },
  { id: "up", short: "Up", label: "Chin up", hint: "Keep facing the camera and lift your chin a little." },
  { id: "down", short: "Down", label: "Chin down", hint: "Keep facing the camera and lower your chin a little." },
  { id: "front_return", short: "Front again", label: "Front again", hint: "Look straight at the camera again." },
] as const

export type FacePoseId = (typeof FACE_POSES)[number]["id"]

/** Photos taken in Add / Edit Staff (one per pose). Backend MAX_STAFF_PHOTOS matches. */
export const REQUIRED_FACE_PHOTOS = FACE_POSES.length

export const PHOTO_RULES = [
  "Only one person in the frame",
  "Good, even light on the face (no strong light behind)",
  "No sunglasses, mask or cap; face not covered",
  "Hold still so the photo is sharp",
  "Take the photo of the real person, not of a photo or screen",
  "Face fills a good part of the frame (50–70 cm from the camera)",
] as const

const POSE_IDS = new Set<string>(FACE_POSES.map((p) => p.id))

export function facePose(id: string | null | undefined) {
  return FACE_POSES.find((p) => p.id === id)
}

/** Rename a file to "pose-<id>.<ext>" so the backend keeps the pose with the stored photo. */
export function withPoseName(file: File, pose: FacePoseId | string): File {
  if (!POSE_IDS.has(pose)) return file
  const ext = (file.name.match(/\.[A-Za-z0-9]+$/)?.[0] ?? ".jpg").toLowerCase()
  return new File([file], `pose-${pose}${ext}`, { type: file.type || "image/jpeg", lastModified: file.lastModified })
}

/** Pose from a file named "...pose-<id>.jpg" (guided capture), else "". */
export function poseFromFileName(file: File): FacePoseId | "" {
  const stem = file.name.replace(/\.[^.]+$/, "")
  const m = stem.match(/(?:^|[_-])pose-([a-z_]+)$/)
  return m && POSE_IDS.has(m[1]) ? (m[1] as FacePoseId) : ""
}

/** Pose of a saved photo from its URL ("staff/<uuid>__<id>.jpg"), else "". */
export function poseFromPhotoUrl(url: string | null | undefined): FacePoseId | "" {
  const clean = (url ?? "").split(/[?#]/)[0]
  const m = clean.match(/__([a-z_]+)\.[A-Za-z]+$/)
  return m && POSE_IDS.has(m[1]) ? (m[1] as FacePoseId) : ""
}

export type FacePhotoCheck = {
  accepted: boolean
  message: string
  pose?: { yaw?: number; pitch?: number }
}

/**
 * Ask the server whether this photo is usable for attendance (one clear face, sharp, lit, real
 * person). Nothing is saved. Never throws.
 */
export async function checkFacePhoto(file: File, pose: FacePoseId | ""): Promise<FacePhotoCheck> {
  const body = new FormData()
  body.append("image", file, file.name || "photo.jpg")
  // Only "is the face clear" is checked. The pose is a guide for the person, not a rule, so it
  // is not sent (without it the server skips the head-angle match).
  void pose
  try {
    const res = await fetch(`${API_BASE_URL}/api/recognition/check-photo/`, {
      method: "POST",
      headers: getAuthHeadersFormData(),
      body,
    })
    if (res.status === 404) {
      // Older backend without the check: let the photo through, it is checked again after saving.
      return { accepted: true, message: "" }
    }
    const data = (await res.json().catch(() => ({}))) as Partial<FacePhotoCheck> & { error?: string; detail?: string }
    if (!res.ok) {
      return { accepted: false, message: data.error || data.detail || `Photo check failed (HTTP ${res.status})` }
    }
    return {
      accepted: Boolean(data.accepted),
      message: data.message || (data.accepted ? "" : "Photo not clear enough"),
      pose: data.pose,
    }
  } catch {
    return { accepted: false, message: "Could not reach the server to check this photo. Try again" }
  }
}
