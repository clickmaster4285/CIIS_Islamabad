import { useQuery } from "@tanstack/react-query"
import { API_BASE_URL, getAuthHeaders } from "@/lib/api"

export type ConnectionState = "ok" | "partial" | "problem" | "idle" | "none"
export type ConnectionKey = "nvr" | "ai" | "cities" | "lane" | "phones"

export type SystemInfo = {
  server: { location_code: string; is_head_office: boolean; time: string; timezone: string }
  retention: { activity_log_days: number; motion_clip_days: number; danger_clip_days: number }
  security: {
    password_min_length: number
    session_hours: number
    ip_max_failures: number
    account_max_failures: number
    window_minutes: number
    activity_log_days: number
    /** Super Admin only. */
    overview?: { users: number; admins: number }
  }
  connections: { key: ConnectionKey; state: ConnectionState; summary: string }[]
}

async function fetchSystemInfo(): Promise<SystemInfo & { receivedAt: number }> {
  const res = await fetch(`${API_BASE_URL}/api/system-info/`, { headers: getAuthHeaders(), cache: "no-store" })
  if (res.status === 403) throw new Error("You do not have permission to see the system settings.")
  if (!res.ok) throw new Error("Could not load the system settings.")
  return { ...((await res.json()) as SystemInfo), receivedAt: Date.now() }
}

export function useSystemInfo() {
  return useQuery({ queryKey: ["system-info"], queryFn: fetchSystemInfo, refetchInterval: 60_000 })
}
