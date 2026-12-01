import { CheckCircle2, AlertTriangle, Loader2, XCircle } from "lucide-react"
import type { AttendanceFaceStatus } from "@/lib/staff-api"
import { cn } from "@/lib/utils"

/** Attendance face enrollment status (InsightFace embeddings built from the staff photos). */
export function AttendanceFaceBadge({
  face,
  className,
}: {
  face?: AttendanceFaceStatus | null
  className?: string
}) {
  const status = face?.status ?? "not_enrolled"
  const label = face?.label ?? "Not enrolled"
  const title = !face
    ? "No attendance face enrollment"
    : status === "training"
      ? "Building the attendance face from the staff photos. This updates by itself."
      : status === "failed"
        ? `Training failed: ${face.error || "unknown error"}`
        : `${label} — ${face.photos}/${face.required} usable photos${face.model ? ` · ${face.model}` : ""}`
  const style =
    status === "enrolled"
      ? "border-emerald-200 bg-emerald-50 text-emerald-700"
      : status === "training"
        ? "border-blue-200 bg-blue-50 text-blue-700"
        : status === "not_enrolled" || status === "failed"
          ? "border-red-200 bg-red-50 text-red-700"
          : "border-amber-200 bg-amber-50 text-amber-800"
  const Icon =
    status === "enrolled"
      ? CheckCircle2
      : status === "training"
        ? Loader2
        : status === "not_enrolled" || status === "failed"
          ? XCircle
          : AlertTriangle
  return (
    <span
      title={title}
      className={cn(
        "inline-flex items-center gap-1 whitespace-nowrap rounded-full border px-2 py-0.5 text-xs font-medium",
        style,
        className
      )}
    >
      <Icon className={cn("h-3.5 w-3.5", status === "training" && "animate-spin")} />
      {label}
    </span>
  )
}
