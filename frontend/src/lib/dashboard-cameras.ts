/** The signed-in user's camera grid on the main dashboard (saved on the server). */
import { API_BASE_URL, getAuthHeaders } from "@/lib/api"

export const GRID_SIZES = [1, 2, 3, 4] as const
export const MAX_TILES = 16

export type DashboardCameraLayout = {
  /** False until the user has set up a grid */
  saved: boolean
  size: number
  /** Camera id or null per tile, row by row */
  slots: (number | null)[]
}

const URL = `${API_BASE_URL}/api/cameras/dashboard-layout/`

export async function fetchDashboardCameraLayout(): Promise<DashboardCameraLayout> {
  const res = await fetch(URL, { headers: getAuthHeaders(), cache: "no-store" })
  if (!res.ok) throw new Error(`Failed to load your camera grid (${res.status})`)
  return res.json()
}

let lastSave: Promise<unknown> = Promise.resolve()

/** Saves run one after another, so quick changes cannot overwrite a newer grid. */
export function saveDashboardCameraLayout(size: number, slots: (number | null)[]): Promise<void> {
  const save = lastSave.then(async () => {
    const res = await fetch(URL, {
      method: "PUT",
      headers: getAuthHeaders(),
      body: JSON.stringify({ size, slots }),
    })
    if (!res.ok) throw new Error(`Your camera grid was not saved (${res.status})`)
  })
  lastSave = save.catch(() => {})
  return save
}

/** Place a camera in a tile. A camera already in another tile swaps places with this one. */
export function placeCamera(slots: (number | null)[], index: number, id: number | null): (number | null)[] {
  const next = Array.from({ length: MAX_TILES }, (_, i) => slots[i] ?? null)
  const from = id == null ? -1 : next.indexOf(id)
  if (from >= 0) next[from] = next[index]
  next[index] = id
  return next
}
