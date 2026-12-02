import type { LucideIcon } from "lucide-react"
import { Crosshair, PersonStanding, ShieldAlert, Smartphone, User, Users } from "lucide-react"

/** True for "cell phone" detections and phone-use alert classes. */
export function isPhoneDetectionClass(className: string): boolean {
  const cls = (className || "").toLowerCase()
  return cls.includes("phone") || cls.includes("mobile")
}

/** Map detection class names (person / cell phone / face) to a matching Lucide icon. */
export function iconForDetectionClass(className: string): LucideIcon {
  const cls = (className || "").toLowerCase().trim()

  if (isPhoneDetectionClass(cls)) return Smartphone
  if (cls.includes("crowd") || cls.includes("people")) return Users
  if (cls === "person" || cls.includes("pedestrian") || cls.includes("human")) return PersonStanding
  if (cls.includes("face") || cls.includes("staff") || cls.includes("officer")) return User
  if (cls.includes("intrusion") || cls.includes("trespass") || cls.includes("suspicious")) {
    return ShieldAlert
  }

  return Crosshair
}

export function detectionIconTone(className: string, isAlert: boolean): string {
  const cls = (className || "").toLowerCase()
  if (cls === "crowd") return "text-red-400"
  if (isPhoneDetectionClass(cls)) return "text-orange-300"
  if (isAlert) return "text-amber-400"
  if (cls.includes("person") || cls.includes("face") || cls.includes("human")) return "text-sky-300"
  return "text-zinc-300"
}
