import { API_BASE_URL, getAuthHeaders } from "@/lib/api"

const BASE = `${API_BASE_URL}/api/infra/lane-devices`

export type LaneRole = "face_entry" | "walkthrough" | "turnstile_face"

export const LANE_ROLE_OPTIONS: { value: LaneRole; label: string }[] = [
  { value: "face_entry", label: "Facial access control" },
  { value: "walkthrough", label: "Walk-through gate" },
  { value: "turnstile_face", label: "Turnstile" },
]

export type LaneDevice = {
  id: number
  role: LaneRole
  role_label: string
  name: string
  ip_address: string
  port: number
  username: string
  has_password: boolean
  is_active: boolean
  attendance_use: "check_in" | "check_out" | "premises_entry" | "premises_exit" | "none"
  attendance_label: string
  pass_message: string
  accepts_faces: boolean
  reports_alarms: boolean
  last_test_ok: boolean | null
  last_test_at: string | null
  last_test_message: string
  device_summary: string
  last_face_sync_at: string | null
  last_face_sync_message: string
  last_alarm_check_at: string | null
  last_alarm_check_message: string
}

export type LaneDeviceLog = {
  id: number
  logged_at: string
  source: string
  level: string
  message: string
  detail: string
}

export type LaneAlarm = {
  id: number
  device_id: number
  role: string
  device_name: string
  alarmed_at: string
  reason: string
  detail: string
}

export type LaneDeviceInput = {
  name: string
  ip_address: string
  port: number
  username: string
  password: string
  is_active: boolean
  attendance_use: "check_in" | "check_out" | "premises_entry" | "premises_exit" | "none"
  pass_message: string
}

async function parseError(res: Response): Promise<string> {
  try {
    const data = (await res.json()) as { detail?: string; message?: string }
    return data.detail || data.message || `Request failed (${res.status})`
  } catch {
    return `Request failed (${res.status})`
  }
}

export async function fetchLaneDevices(): Promise<{ devices: LaneDevice[]; alarms: LaneAlarm[] }> {
  const res = await fetch(`${BASE}/`, { headers: getAuthHeaders(), cache: "no-store" })
  if (!res.ok) throw new Error(await parseError(res))
  return res.json()
}

export async function createLaneDevice(role: LaneRole, name: string): Promise<LaneDevice> {
  const res = await fetch(`${BASE}/`, {
    method: "POST",
    headers: getAuthHeaders(),
    body: JSON.stringify({ role, name, port: 80, is_active: true }),
  })
  if (!res.ok) throw new Error(await parseError(res))
  return res.json()
}

export type LaneDevicePass = {
  id: number
  staff_name: string
  seen_at: string
  image: string
  label: string
  check_in: string | null
  check_out: string | null
  status: string
}

export async function fetchLaneDevice(id: number): Promise<{
  device: LaneDevice
  logs: LaneDeviceLog[]
  alarms: LaneAlarm[]
  passes: LaneDevicePass[]
}> {
  const res = await fetch(`${BASE}/${id}/`, { headers: getAuthHeaders(), cache: "no-store" })
  if (!res.ok) throw new Error(await parseError(res))
  return res.json()
}

export async function refreshLaneDeviceLogs(id: number): Promise<{
  ok: boolean
  message: string
  pulled: number
  logs: LaneDeviceLog[]
  passes: LaneDevicePass[]
}> {
  const res = await fetch(`${BASE}/${id}/logs/`, { method: "POST", headers: getAuthHeaders() })
  if (!res.ok) throw new Error(await parseError(res))
  return res.json()
}

export async function saveLaneDevice(id: number, body: LaneDeviceInput): Promise<LaneDevice> {
  const res = await fetch(`${BASE}/${id}/`, {
    method: "PUT",
    headers: getAuthHeaders(),
    body: JSON.stringify(body),
  })
  if (!res.ok) throw new Error(await parseError(res))
  return res.json()
}

export async function deleteLaneDevice(id: number): Promise<void> {
  const res = await fetch(`${BASE}/${id}/`, { method: "DELETE", headers: getAuthHeaders() })
  if (!res.ok && res.status !== 204) throw new Error(await parseError(res))
}

export async function testLaneDevice(id: number): Promise<{ ok: boolean; message: string; device: LaneDevice }> {
  const res = await fetch(`${BASE}/${id}/test/`, { method: "POST", headers: getAuthHeaders() })
  if (!res.ok) throw new Error(await parseError(res))
  return res.json()
}

export async function checkLaneAlarm(id: number): Promise<{
  ok: boolean
  alarming?: boolean
  message: string
  alarms: LaneAlarm[]
}> {
  const res = await fetch(`${BASE}/${id}/alarm/`, { method: "POST", headers: getAuthHeaders() })
  if (!res.ok) throw new Error(await parseError(res))
  return res.json()
}

export async function sendLaneFaces(id: number): Promise<{
  ok: boolean
  message: string
  sent: number
  failed: number
  device: LaneDevice
}> {
  const res = await fetch(`${BASE}/${id}/send-faces/`, { method: "POST", headers: getAuthHeaders() })
  if (!res.ok) throw new Error(await parseError(res))
  return res.json()
}
