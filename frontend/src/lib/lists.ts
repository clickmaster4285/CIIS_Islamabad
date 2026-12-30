import { useSyncExternalStore } from "react"
import { API_BASE_URL, getAuthHeaders, getStoredToken } from "@/lib/api"

/**
 * Central dropdown lists, managed in System Configuration → Lists & Options.
 * They are loaded when the app shell opens; the arrays below are filled in place, so every
 * page that imports them (also as LOCATION_OPTIONS / ROLE_OPTIONS) sees the current entries.
 */
export type ListKind = "role" | "location" | "bps" | "transfer_from" | "transfer_to"
export type ListOption = { value: string; label: string }

const lists: Record<ListKind, ListOption[]> = {
  role: [],
  location: [],
  bps: [],
  transfer_from: [],
  transfer_to: [],
}
/** Also has the switched-off entries, so old records still show their name. */
const labels: Record<ListKind, Map<string, string>> = {
  role: new Map(),
  location: new Map(),
  bps: new Map(),
  transfer_from: new Map(),
  transfer_to: new Map(),
}
const KINDS = Object.keys(lists) as ListKind[]

export const ROLE_LIST = lists.role
export const LOCATION_LIST = lists.location
export const BPS_LIST = lists.bps
export const TRANSFER_FROM_LIST = lists.transfer_from
export const TRANSFER_TO_LIST = lists.transfer_to

export function listLabel(kind: ListKind, value: string | null | undefined): string | undefined {
  return value ? labels[kind].get(value) : undefined
}

/** The list for a form, plus the saved value when it is no longer offered. */
export function optionsWith(options: readonly ListOption[], kind: ListKind, value: string | undefined): readonly ListOption[] {
  if (!value || options.some((o) => o.value === value)) return options
  return [{ value, label: listLabel(kind, value) ?? value.replace(/_/g, " ") }, ...options]
}

type Status = "loading" | "ready" | "failed"
let status: Status = "loading"
let version = 0
const listeners = new Set<() => void>()

function publish(next: Status) {
  status = next
  version += 1
  listeners.forEach((fn) => fn())
}

export async function refreshLists(): Promise<void> {
  if (!getStoredToken()) return
  try {
    const res = await fetch(`${API_BASE_URL}/api/lists/`, { headers: getAuthHeaders(), cache: "no-store" })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const data = (await res.json()) as Record<ListKind, (ListOption & { active: boolean })[]>
    for (const kind of KINDS) {
      const rows = data[kind] ?? []
      lists[kind].splice(0, Infinity, ...rows.filter((r) => r.active).map(({ value, label }) => ({ value, label })))
      labels[kind] = new Map(rows.map((r) => [r.value, r.label]))
    }
    publish("ready")
  } catch {
    // Keep what we have; only the first load has nothing to fall back on.
    if (status !== "ready") publish("failed")
  }
}

/** Re-renders the caller when the lists change. */
export function useListsStatus(): Status {
  useSyncExternalStore(
    (fn) => {
      listeners.add(fn)
      return () => listeners.delete(fn)
    },
    () => version
  )
  return status
}

// ---------------------------------------------------------------- management (Super Admin)

export type ManagedOption = {
  id: number
  kind: ListKind
  value: string
  label: string
  is_active: boolean
  /** Part of the program: can be renamed or switched off, not deleted. */
  is_builtin: boolean
  modules: string[]
  used_by: number
}

async function request<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  const res = await fetch(`${API_BASE_URL}/api/lists/manage/${path}`, {
    method,
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store",
  })
  if (res.status === 204) return undefined as T
  const data: unknown = await res.json().catch(() => null)
  if (!res.ok) {
    if (res.status === 403) throw new Error("Only the Super Admin can manage the lists.")
    const detail = (data as { detail?: unknown } | null)?.detail
    throw new Error(typeof detail === "string" ? detail : "The change could not be saved.")
  }
  return data as T
}

export const fetchManagedLists = () => request<{ editable: boolean; options: ManagedOption[] }>("")
export const addListOption = (body: { kind: ListKind; label: string; code?: string; modules?: string[] }) =>
  request<ManagedOption>("", "POST", body)
export const changeListOption = (
  id: number,
  body: Partial<Pick<ManagedOption, "label" | "is_active" | "modules">>
) => request<ManagedOption>(`${id}/`, "PATCH", body)
export const deleteListOption = (id: number) => request<void>(`${id}/`, "DELETE")
