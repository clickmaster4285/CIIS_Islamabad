import { useCallback, useEffect, useRef, useState } from "react"
import { acquireWallLock, releaseWallLock, type WallLockStatus } from "@/lib/ops-central-api"

const RENEW_MS = 15_000

/**
 * Hold the All Cities wall while this page is open (one viewer at a time).
 *
 * Renews the server lease every 15 s. A user who is waiting retries on the same timer, so
 * the wall opens for them by itself once the current viewer leaves or their lease expires.
 */
export function useWallLock(enabled: boolean) {
  const [held, setHeld] = useState(false)
  const [status, setStatus] = useState<WallLockStatus | null>(null)
  const [checked, setChecked] = useState(false)
  const heldRef = useRef(false)

  const apply = useCallback((granted: boolean, next: WallLockStatus) => {
    heldRef.current = granted
    setHeld(granted)
    setStatus(next)
    setChecked(true)
  }, [])

  useEffect(() => {
    if (!enabled) return
    let cancelled = false
    const tick = async () => {
      try {
        const { granted, status: next } = await acquireWallLock(false)
        if (!cancelled) apply(granted, next)
      } catch {
        // Network blip: keep the current state; the next renewal retries.
        if (!cancelled) setChecked(true)
      }
    }
    void tick()
    const id = window.setInterval(() => void tick(), RENEW_MS)
    const onPageHide = () => {
      if (heldRef.current) releaseWallLock()
    }
    window.addEventListener("pagehide", onPageHide)
    return () => {
      cancelled = true
      window.clearInterval(id)
      window.removeEventListener("pagehide", onPageHide)
      if (heldRef.current) {
        heldRef.current = false
        releaseWallLock()
      }
    }
  }, [enabled, apply])

  /** Super admin only: take the wall from the current viewer. */
  const takeOver = useCallback(async () => {
    const { granted, status: next } = await acquireWallLock(true)
    apply(granted, next)
  }, [apply])

  return { held, status, checked, takeOver }
}
