import { API_BASE_URL, getAuthHeaders } from "@/lib/api"

export type AccessPass = {
  key: string
  event: "check_in" | "check_out" | "passed" | "unknown" | "refused" | "phone"
  name: string
  employee_id: string
  place: string
  at: string
  status: string
  image: string
  /** The reader's own wording: title, then more lines. Empty = the usual wording. */
  message?: string
}

export type AccessPassCursor = { last_pass: number; last_log: number; last_alert: number }

/** Passes after the cursor, as soon as there is one (the server holds the answer for up to 20 seconds;
 * live = false: it could not). Without a cursor, only the cursor to start from. Null = this user may not see them. */
export async function fetchAccessPasses(
  cursor: AccessPassCursor | null
): Promise<(AccessPassCursor & { live: boolean; passes: AccessPass[] }) | null> {
  const query = cursor ? `?after_pass=${cursor.last_pass}&after_log=${cursor.last_log}&after_alert=${cursor.last_alert}&wait=1` : ""
  const res = await fetch(`${API_BASE_URL}/api/infra/access-passes/${query}`, {
    headers: getAuthHeaders(),
    cache: "no-store",
    signal: AbortSignal.timeout(40_000),
  })
  if (res.status === 401 || res.status === 403) return null
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  return res.json()
}
