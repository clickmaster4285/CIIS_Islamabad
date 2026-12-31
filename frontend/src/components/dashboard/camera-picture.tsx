import { useEffect, useState } from "react"
import { API_BASE_URL, getAuthHeaders, withUrlToken } from "@/lib/api"
import { getRawMjpegUrl, type CameraRecord } from "@/lib/cameras-api"
import { opsMjpegUrlToJpeg } from "@/lib/ops-central-api"

/**
 * Browsers open only 6 connections to one site over HTTP/1.1 and a live MJPEG feed holds one for
 * good, so grids above 2x2 fetch single pictures, a few at a time, and leave room for the page.
 */
const MAX_AT_ONCE = 3
const PAUSE_MS = 700
const RETRY_MS = 4000

let running = 0
const waiting: (() => void)[] = []

async function takeTurn(): Promise<void> {
  if (running < MAX_AT_ONCE) running += 1
  else await new Promise<void>((resolve) => waiting.push(resolve))
}

function endTurn(): void {
  const next = waiting.shift()
  if (next) next()
  else running -= 1
}

function pictureUrl(camera: CameraRecord): string | null {
  const url = getRawMjpegUrl(camera)
  if (!url) return null
  return url.startsWith("/ml/") ? url.replace("/mjpeg", "/jpeg") : opsMjpegUrlToJpeg(url)
}

/** The camera straight from its NVR, with no AI server in between. */
function nvrViewUrl(camera: CameraRecord, query: string): string {
  return `${API_BASE_URL}/api/cameras/${camera.id}/view/?kind=${query}`
}

/** One camera as a picture that keeps refreshing. `direct` asks the NVR instead of the AI server.
 * NVRs squeeze widescreen video to 704x576; filling the tile restores its shape without black sides. */
export function CameraPicture({ camera, direct }: { camera: CameraRecord; direct?: boolean }) {
  const url = direct ? nvrViewUrl(camera, "jpeg") : pictureUrl(camera)
  const [src, setSrc] = useState<string | null>(null)
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    if (!url) return
    const stop = new AbortController()
    let shown = ""
    const pause = (ms: number) => new Promise((resolve) => window.setTimeout(resolve, ms))

    const run = async () => {
      while (!stop.signal.aborted) {
        if (document.visibilityState !== "visible") {
          await pause(PAUSE_MS)
          continue
        }
        await takeTurn()
        let ok = false
        try {
          if (stop.signal.aborted) return
          const res = await fetch(url, {
            headers: getAuthHeaders(),
            cache: "no-store",
            signal: AbortSignal.any([stop.signal, AbortSignal.timeout(10_000)]),
          })
          const picture = res.ok ? await res.blob() : null
          if (stop.signal.aborted) return
          if (picture?.type.startsWith("image/")) {
            const old = shown
            shown = window.URL.createObjectURL(picture)
            setSrc(shown)
            if (old) window.setTimeout(() => window.URL.revokeObjectURL(old), 1000)
            ok = true
          }
        } catch {
          /* tried again below */
        } finally {
          endTurn()
        }
        if (stop.signal.aborted) return
        setFailed(!ok)
        await pause(ok ? PAUSE_MS : RETRY_MS)
      }
    }
    void run()
    return () => {
      stop.abort()
      if (shown) window.URL.revokeObjectURL(shown)
    }
  }, [url])

  return (
    <div className="relative h-full w-full bg-black">
      {src ? <img src={src} alt={camera.name} className="h-full w-full object-fill" /> : null}
      {!src || failed ? (
        <span className="absolute inset-0 flex items-center justify-center text-xs text-white/80">
          <span className="rounded bg-black/60 px-2 py-1">
            {!url ? "No video address" : failed ? "No picture, trying again…" : "Loading…"}
          </span>
        </span>
      ) : null}
    </div>
  )
}

/** Live video straight from the NVR. Shows refreshing pictures where the NVR's video port is blocked. */
export function NvrLiveVideo({ camera, large }: { camera: CameraRecord; large?: boolean }) {
  const [blocked, setBlocked] = useState(false)
  const [visible, setVisible] = useState(() => document.visibilityState === "visible")

  useEffect(() => {
    const onChange = () => setVisible(document.visibilityState === "visible")
    document.addEventListener("visibilitychange", onChange)
    return () => document.removeEventListener("visibilitychange", onChange)
  }, [])

  if (blocked) return <CameraPicture camera={camera} direct />
  return (
    <div className="relative h-full w-full bg-black">
      {/* Behind the video, so it shows only until the first frame. */}
      <span className="absolute inset-0 flex items-center justify-center text-xs text-white/80">Loading…</span>
      {visible ? (
        <img
          src={withUrlToken(nvrViewUrl(camera, large ? "mjpeg&quality=main" : "mjpeg"))}
          alt={camera.name}
          className="relative h-full w-full object-fill"
          onError={() => setBlocked(true)}
        />
      ) : null}
    </div>
  )
}
