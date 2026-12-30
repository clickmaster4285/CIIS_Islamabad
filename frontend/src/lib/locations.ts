import { LOCATION_LIST, listLabel } from "@/lib/lists";

/** Customs station / office locations; managed in System Configuration → Lists & Options. */
export const LOCATION_OPTIONS = LOCATION_LIST;

export type LocationCode = string;

export function locationLabel(code: string | null | undefined): string {
  if (!code) return "—";
  return listLabel("location", code) ?? code.replace(/_/g, " ");
}

/** Map free-text posting / branch fields onto a system location code when possible. */
export function inferLocationCode(...parts: Array<string | null | undefined>): LocationCode | "" {
  const blobs = parts.filter(Boolean).join(" ").toUpperCase();
  if (!blobs) return "";
  const normalized = blobs.replace(/\s+/g, "_");
  for (const opt of LOCATION_OPTIONS) {
    if (normalized.includes(opt.value) || blobs.includes(opt.label.toUpperCase())) {
      return opt.value;
    }
  }
  return "";
}
