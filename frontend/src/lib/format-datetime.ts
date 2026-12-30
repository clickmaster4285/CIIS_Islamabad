/** Local date-time, or an em dash when the value is missing or invalid. */
export function formatWhen(iso: string | null | undefined): string {
  if (!iso) return "—"
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString()
}

/** Short local date, or an em dash when the value is missing. */
export function formatShortDate(value: string | null | undefined): string {
  if (!value) return "—"
  try {
    return new Date(value).toLocaleDateString(undefined, { dateStyle: "short" })
  } catch {
    return value
  }
}

/** Short local date and time, or an em dash when the value is missing. */
export function formatShortDateTime(value: string | null | undefined): string {
  if (!value) return "—"
  try {
    return new Date(value).toLocaleString(undefined, { dateStyle: "short", timeStyle: "short" })
  } catch {
    return value
  }
}

/** Report date-time. Invalid values stay as the original text. */
export function formatReportDateTime(value?: string): string {
  if (!value?.trim()) return "—"
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return value
  return parsed.toLocaleString()
}

/** Day, short month, and year, or an em dash when the value is missing or invalid. */
export function formatDayMonthYear(value: string): string {
  if (!value) return "—"
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return "—"
  return date.toLocaleDateString(undefined, { day: "2-digit", month: "short", year: "numeric" })
}

/** 12-hour clock time, or an em dash when the value is missing or invalid. */
export function formatClockTime(value: string): string {
  if (!value) return "—"
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return "—"
  return date.toLocaleTimeString("en-US", {
    hour: "2-digit",
    minute: "2-digit",
    hour12: true,
  })
}
