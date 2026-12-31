/**
 * Dashboard "At a Glance" stats: warehouse, AI analytics and HR numbers.
 */
import { API_BASE_URL, getAuthHeaders } from "@/lib/api"

export type DashboardGlance = {
  warehouse: { active_operations: number; pending_items: number }
  analytics: {
    /** Busiest 4-hour window of staff check-ins, e.g. "8AM - 12PM"; null when there are none */
    peak_hours: string | null
    /** Check-ins that were not late, 0–100; null when there are none */
    on_time_pct: number | null
    window_days: number
  }
  hr: {
    employees: number
    present_today: number
    /** Checked in and not checked out yet */
    in_office: number
    checked_out: number
    late_today: number
    /** Approved leave covering today */
    on_leave: number
    /** Neither here nor on leave */
    not_arrived: number
    pending_leave: number
  }
  generated_at: string
}

export async function fetchDashboardGlance(): Promise<DashboardGlance> {
  const res = await fetch(`${API_BASE_URL}/api/dashboard/glance/`, {
    headers: getAuthHeaders(),
    cache: "no-store",
  })
  if (!res.ok) throw new Error(`Failed to load dashboard stats (${res.status})`)
  return res.json()
}
