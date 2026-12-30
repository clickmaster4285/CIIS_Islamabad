import { useEffect, useRef, useState } from "react"
import { useNavigate } from "react-router-dom"
import { Bell, UserRound, X } from "lucide-react"
import { Button } from "@/components/ui/button"
import { fetchAccessPasses, type AccessPass, type AccessPassCursor } from "@/lib/access-pass-api"
import { getStoredUser } from "@/lib/auth"
import { beepOnce, prepareBeep } from "@/lib/beep"
import { resolveMediaUrl } from "@/lib/cameras-api"
import { isPathAllowedForRole } from "@/lib/role-access"
import { cn } from "@/lib/utils"
import { ROUTES } from "@/routes/config"

const SHOW_MS = 10_000
const MAX_CARDS = 4
const ASK_LATER_KEY = "ciis.access-notify.ask-later"

const EVENTS: Record<AccessPass["event"], { title: string; tone: string }> = {
  check_in: { title: "Checked in", tone: "border-l-emerald-500" },
  check_out: { title: "Checked out", tone: "border-l-blue-500" },
  passed: { title: "Passed access control", tone: "border-l-slate-400" },
  unknown: { title: "Not in Employees", tone: "border-l-red-500" },
  refused: { title: "Face not recognised", tone: "border-l-red-500" },
}

const canNotify = () => typeof Notification !== "undefined" && window.isSecureContext

function details(p: AccessPass): string {
  const time = new Date(p.at).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })
  const late = p.status.toLowerCase() === "late" ? " · Late" : ""
  return `${p.place} · ${time}${late}`
}

function showOnDesktop(p: AccessPass, silent: boolean, onOpen: () => void) {
  if (!canNotify() || Notification.permission !== "granted") return
  try {
    const n = new Notification(`${p.name}: ${EVENTS[p.event].title}`, {
      body: details(p),
      icon: p.image ? resolveMediaUrl(p.image) : "/custom-logo.PNG",
      silent, // Windows plays its own sound only when our beep could not
      tag: p.key, // the same pass from a second open tab replaces this one
    })
    n.onclick = () => {
      window.focus()
      onOpen()
      n.close()
    }
  } catch {
    // Phones do not allow this kind of notification; the card in the app is still shown.
  }
}

/** Shows every face pass at an access control: a card in the app and a desktop notification. */
export function AccessPassNotifier() {
  const navigate = useNavigate()
  const [cards, setCards] = useState<AccessPass[]>([])
  const [ask, setAsk] = useState(false)

  const open = () => {
    const user = getStoredUser()
    const to = [ROUTES.ATTENDANCE, ROUTES.INFRASTRUCTURE_LANE_DEVICES].find((path) =>
      isPathAllowedForRole(path, user?.role, user?.allowed_modules)
    )
    if (to) navigate(to)
  }
  const openRef = useRef(open)
  useEffect(() => {
    openRef.current = open
  })

  useEffect(() => {
    let cursor: AccessPassCursor | null = null
    let busy = false
    let stopped = false
    const timers = new Set<number>()
    const stopBeep = prepareBeep()
    const worker = new Worker(new URL("../lib/ticker.worker.ts", import.meta.url), { type: "module" })

    const poll = async () => {
      if (busy || stopped) return
      busy = true
      try {
        const data = await fetchAccessPasses(cursor)
        if (stopped) return
        if (!data) {
          stopped = true
          worker.terminate()
          return
        }
        if (!cursor && canNotify() && Notification.permission === "default" && !localStorage.getItem(ASK_LATER_KEY)) {
          setAsk(true)
        }
        cursor = { last_pass: data.last_pass, last_log: data.last_log }
        if (!data.passes.length) return
        const beeped = beepOnce(data.passes[data.passes.length - 1].key)
        data.passes.forEach((p) => showOnDesktop(p, beeped, () => openRef.current()))
        setCards((old) => [...data.passes.slice().reverse(), ...old].slice(0, MAX_CARDS))
        const keys = new Set(data.passes.map((p) => p.key))
        const timer = window.setTimeout(() => {
          timers.delete(timer)
          setCards((old) => old.filter((c) => !keys.has(c.key)))
        }, SHOW_MS)
        timers.add(timer)
      } catch {
        // Server not reachable: the next tick tries again from the same place.
      } finally {
        busy = false
      }
    }

    worker.onmessage = () => void poll()
    void poll()
    return () => {
      stopped = true
      stopBeep()
      worker.terminate()
      timers.forEach((t) => window.clearTimeout(t))
    }
  }, [])

  if (!ask && !cards.length) return null
  return (
    <div className="pointer-events-none fixed right-4 top-24 z-50 flex w-80 max-w-[calc(100vw-2rem)] flex-col gap-2 md:top-20" aria-live="polite">
      {ask && (
        <div className="pointer-events-auto rounded-lg border bg-card p-4 shadow-lg">
          <p className="flex items-center gap-2 text-sm font-semibold">
            <Bell className="h-4 w-4 text-primary" />
            Desktop notifications
          </p>
          <p className="mt-1 text-sm text-muted-foreground">
            Show a notification on this computer when someone passes an access control?
          </p>
          <div className="mt-3 flex gap-2">
            <Button size="sm" onClick={() => void Notification.requestPermission().finally(() => setAsk(false))}>
              Turn on
            </Button>
            <Button
              size="sm"
              variant="ghost"
              onClick={() => {
                localStorage.setItem(ASK_LATER_KEY, "1")
                setAsk(false)
              }}
            >
              No thanks
            </Button>
          </div>
        </div>
      )}
      {cards.map((p) => (
        <div key={p.key} className={cn("pointer-events-auto flex items-center gap-3 rounded-lg border border-l-4 bg-card p-3 shadow-lg", EVENTS[p.event].tone)}>
          <button type="button" onClick={open} className="flex min-w-0 flex-1 items-center gap-3 text-left">
            {p.image ? (
              <img src={resolveMediaUrl(p.image)} alt="" className="h-12 w-12 shrink-0 rounded-md object-cover" />
            ) : (
              <span className="flex h-12 w-12 shrink-0 items-center justify-center rounded-md bg-muted">
                <UserRound className="h-6 w-6 text-muted-foreground" />
              </span>
            )}
            <span className="min-w-0">
              <span className="block truncate text-sm font-semibold">{p.name}</span>
              <span className="block text-sm">{EVENTS[p.event].title}</span>
              <span className="block truncate text-xs text-muted-foreground">{details(p)}</span>
            </span>
          </button>
          <button
            type="button"
            aria-label="Close"
            className="self-start text-muted-foreground hover:text-foreground"
            onClick={() => setCards((old) => old.filter((c) => c.key !== p.key))}
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      ))}
    </div>
  )
}
