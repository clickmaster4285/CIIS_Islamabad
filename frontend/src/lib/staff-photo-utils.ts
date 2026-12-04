import type { UploadValue } from "@/components/hr/add-staff/step2-documents-upload"
import { staffMediaPathFromUrl } from "@/lib/staff-api"
import { REQUIRED_FACE_PHOTOS, checkFacePhoto, poseFromFileName, poseFromPhotoUrl, type FacePoseId } from "@/lib/face-poses"

/** Move the chosen profile photo to index 0 (backend mirrors first path as profile_image). */
export function photosOrderedForProfile(
  photos: UploadValue[],
  profileIndex: number
): UploadValue[] {
  if (photos.length === 0) return photos
  const idx = Math.min(Math.max(0, profileIndex), photos.length - 1)
  if (idx === 0) return photos
  const selected = photos[idx]
  return [selected, ...photos.filter((_, i) => i !== idx)]
}

/** True when the profile slot is an existing server path (not a new File). */
export function profileIsExistingPath(
  photos: UploadValue[],
  profileIndex: number
): boolean {
  if (photos.length === 0) return false
  const idx = Math.min(Math.max(0, profileIndex), photos.length - 1)
  const photo = photos[idx]
  return !(photo.file instanceof File) && Boolean(photo.previewUrl)
}

/** First newly uploaded file — used as profile_image on save. */
export function primaryStaffPhotoFile(photos: UploadValue[]): File | undefined {
  const match = photos.find((p) => p.file instanceof File)
  return match?.file ?? undefined
}

/** New photos to upload: only ones the face check accepted. */
export function newStaffPhotoFiles(photos: UploadValue[]): File[] {
  return photos
    .filter((p) => !p.checkError && !p.validating)
    .map((p) => p.file)
    .filter((f): f is File => f instanceof File)
}

/** Pose slot of a photo (new capture or saved photo); "" = unlabelled. */
export function photoPose(p: UploadValue): string {
  return p.pose || poseFromPhotoUrl(p.previewUrl) || ""
}

/** Server-stored photo paths to retain on update (existing previews only). */
export function existingStaffPhotoPaths(photos: UploadValue[]): string[] {
  return photos
    .filter((p) => !(p.file instanceof File) && p.previewUrl)
    .map((p) => staffMediaPathFromUrl(p.previewUrl!))
    .filter(Boolean)
}

function revokeBlobUrl(url: string | null | undefined): void {
  if (url?.startsWith("blob:")) URL.revokeObjectURL(url)
}

/** Show previews immediately; face check runs afterward. */
export function createStaffPhotoPreviews(files: File[]): UploadValue[] {
  return files.map((file) => ({
    file,
    previewUrl: URL.createObjectURL(file),
    validating: true,
  }))
}

/**
 * Merge newly accepted uploads. New files replace server-only previews (edit mode)
 * so profile_image always maps to the latest upload.
 */
export function mergeStaffPhotos(prev: UploadValue[], accepted: UploadValue[], max = REQUIRED_FACE_PHOTOS): UploadValue[] {
  if (accepted.length === 0) return prev.slice(0, max)

  const keptFiles = prev.filter((p) => p.file instanceof File)
  const next = [...accepted, ...keptFiles].slice(0, max)
  const keptPreviewUrls = new Set(next.map((p) => p.previewUrl).filter(Boolean))

  for (const p of prev) {
    if (p.previewUrl && !keptPreviewUrls.has(p.previewUrl)) {
      revokeBlobUrl(p.previewUrl)
    }
  }

  return next
}

/** Revoke blob preview URLs on component unmount. */
export function revokeStaffUploadBlobs(uploads: {
  staffPhotos: UploadValue[]
  cnicFront: UploadValue
  cnicBack: UploadValue
  appointmentLetter: UploadValue
  additionalDocument: UploadValue
}): void {
  for (const p of uploads.staffPhotos) revokeBlobUrl(p.previewUrl)
  for (const item of [
    uploads.cnicFront,
    uploads.cnicBack,
    uploads.appointmentLetter,
    uploads.additionalDocument,
  ]) {
    revokeBlobUrl(item.previewUrl)
  }
}

type StaffPhotoUploadOptions = {
  files: File[]
  currentCount: number
  max?: number
  setPhotos: (update: (prev: UploadValue[]) => UploadValue[]) => void
  onValidationError: (message: string) => void
}

/**
 * Add guided recognition photos with instant preview, then check each one on the server with
 * the same face check enrollment uses (plus the pose angle).
 *
 * - A file named "pose-<id>.jpg" (camera capture for a chosen slot) goes into that slot and
 *   replaces whatever was there (retake). Other files fill the next empty slots in order.
 * - A rejected photo stays in its slot with the reason (checkError) so HR can see exactly
 *   which shot failed and retake it; it is never uploaded.
 */
export async function ingestStaffPhotoFiles({
  files,
  currentCount,
  max = REQUIRED_FACE_PHOTOS,
  setPhotos,
  onValidationError,
}: StaffPhotoUploadOptions): Promise<void> {
  const explicit = files.filter((f) => poseFromFileName(f))
  const plain = files.filter((f) => !poseFromFileName(f)).slice(0, Math.max(0, max - currentCount))
  const batch = [...explicit, ...plain]
  if (batch.length === 0) return

  const staged: UploadValue[] = batch.map((file) => ({
    file,
    previewUrl: URL.createObjectURL(file),
    validating: true,
    pose: poseFromFileName(file),
  }))

  setPhotos((prev) => {
    const replaced = new Set(staged.map((s) => s.pose).filter(Boolean))
    const kept = prev.filter((p) => {
      if (replaced.has(photoPose(p))) {
        revokeBlobUrl(p.previewUrl)
        return false
      }
      return true
    })
    // Uploaded files keep no pose (any clear photo is fine); only camera captures are taken
    // for a pose, and only those get the head-angle check.
    return [...kept, ...staged].slice(0, max)
  })

  await Promise.all(
    staged.map(async (item) => {
      if (!item.file) return
      const result = await checkFacePhoto(item.file, (item.pose || "") as FacePoseId | "")
      setPhotos((prev) =>
        prev.map((p) =>
          p.previewUrl === item.previewUrl
            ? { ...p, validating: false, checkError: result.accepted ? undefined : result.message }
            : p
        )
      )
      if (!result.accepted) onValidationError(result.message)
    })
  )
}
