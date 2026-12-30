import type { Tone } from "@/components/settings/settings-ui"

export type ActivityKind = "login" | "failed" | "view" | "change" | "delete" | "other"

export const ACTIVITY_KINDS: Record<ActivityKind, { label: string; tone: Tone }> = {
  login: { label: "Sign-ins", tone: "green" },
  failed: { label: "Failed sign-ins", tone: "red" },
  view: { label: "Pages opened", tone: "gray" },
  change: { label: "Changes", tone: "blue" },
  delete: { label: "Deletions", tone: "amber" },
  other: { label: "Other", tone: "gray" },
}

/** Plain words for a stored log action such as "POST /api/auth/login (success)". */
export function describeActivity(action: string | null | undefined): {
  kind: ActivityKind
  label: string
  detail: string
} {
  const text = (action ?? "").trim()
  if (text.startsWith("POST /api/auth/login")) {
    if (text.includes("(success)")) return { kind: "login", label: "Signed in", detail: "" }
    return {
      kind: "failed",
      label: "Sign-in failed",
      detail: "",
    }
  }
  if (text === "LOGIN") return { kind: "login", label: "Signed in on phone", detail: "" }
  if (/^\w+ \/api\/auth\/(web-)?logout/.test(text)) return { kind: "other", label: "Signed out", detail: "" }
  const viewed = text.match(/^(?:\[client\] )?Viewed (.+)$/)
  if (viewed) return { kind: "view", label: "Opened page", detail: viewed[1] }
  const call = text.match(/^(POST|PUT|PATCH|DELETE) (.+)$/)
  if (call) {
    if (call[1] === "DELETE") return { kind: "delete", label: "Deleted", detail: call[2] }
    return { kind: "change", label: call[1] === "POST" ? "Submitted" : "Updated", detail: call[2] }
  }
  return { kind: "other", label: "Activity", detail: text.replace(/^\[client\] /, "") }
}
