import { API_BASE_URL, getAuthHeaders } from "@/lib/api"

export type AccessPass = {
  key: string
  event: "check_in" | "check_out" | "passed" | "unknown" | "refused"
  name: string
  employee_id: string
  place: string
  at: string
  status: string
  image: string
}

export type AccessPassCursor = { last_pass: number; last_log: number }

/** Passes after the cursor; without one, only the cursor to start from. Null = this user may not see them. */
export async function fetchAccessPasses(
  cursor: AccessPassCursor | null
): Promise<(AccessPassCursor & { passes: AccessPass[] }) | null> {
  const query = cursor ? `?after_pass=${cursor.last_pass}&after_log=${cursor.last_log}` : ""
  const res = await fetch(`${API_BASE_URL}/api/infra/access-passes/${query}`, {
    headers: getAuthHeaders(),
    cache: "no-store",
  })
  if (res.status === 401 || res.status === 403) return null
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  return res.json()
}
