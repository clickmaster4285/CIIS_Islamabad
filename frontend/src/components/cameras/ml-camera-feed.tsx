import { useCallback, useEffect, useRef, useState } from "react"
import { Maximize2, Minimize2, WifiOff } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  fetchMlLiveDetections,
  getMlLiveMultipartUrl,
  getRawMjpegUrl,
  cameraSourceLabel,
  type CameraRecord,
} from "@/lib/cameras-api"
import { cn } from "@/lib/utils"
import { CUSTOMS_LOGO_SRC } from "@/lib/brand"

type DetectionBox = {
  class_name?: string
  label: string
  confidence: number
  bbox: [number, number, number, number]
  alert?: boolean
}

type MlCameraFeedProps = {
  camera: CameraRecord
  /** Extra detection JSON polling — off by default; overlays are already on the MJPEG. */
  pollMl?: boolean
  /**
   * Prefer the clean camera feed (no YOLO boxes). Dashboard uses this.
   * Default keeps the AI-annotated ML live stream for ops/management views.
   */
  preferRaw?: boolean
  showOverlay?: boolean
  pollIntervalMs?: number
  className?: string
  showBrandLogo?: boolean
  showFullscreenButton?: boolean
  /** Fill the tile: NVRs send widescreen video squeezed to 704x576, which leaves black sides. */
  fill?: boolean
  onDetections?: (boxes: DetectionBox[]) => void
  onMlError?: (message: string) => void
  onScanStart?: () => void
}

const TEKEYE_LOGO_SRC = CUSTOMS_LOGO_SRC

function StreamBrandMarks() {
  return (
    <>
      <div
        className="absolute top-3 left-3 z-10 rounded-lg border border-white/10 bg-black/50 px-3 py-2 pointer-events-none backdrop-blur-sm"
        aria-hidden
      >
        <img
          src={TEKEYE_LOGO_SRC}
          alt="Pakistan Customs"
          className="h-12 w-auto max-w-[180px] object-contain sm:h-14"
        />
      </div>
      <div
        className="absolute bottom-3 right-3 z-10 rounded-lg border border-white/10 bg-black/50 px-4 py-2.5 pointer-events-none backdrop-blur-sm"
        aria-hidden
      >
        <span className="text-xl font-extrabold uppercase tracking-[0.16em] text-white sm:text-2xl">
          CIIS
        </span>
      </div>
    </>
  )
}

export function MlCameraFeed({
  camera,
  pollMl = false,
  preferRaw = false,
  pollIntervalMs = 5000,
  className = "",
  showBrandLogo = true,
  showFullscreenButton = false,
  fill = false,
  onDetections,
  onMlError,
  onScanStart,
}: MlCameraFeedProps) {
  const [mlError, setMlError] = useState<string | null>(null)
  const [streamError, setStreamError] = useState<string | null>(null)
  const [streamRetry, setStreamRetry] = useState(0)
  const [isFullscreen, setIsFullscreen] = useState(false)
  const [pageVisible, setPageVisible] = useState(
    () => typeof document === "undefined" || document.visibilityState === "visible"
  )
  const retryTimer = useRef<number | null>(null)

  useEffect(() => {
    const onVis = () => setPageVisible(document.visibilityState === "visible")
    document.addEventListener("visibilitychange", onVis)
    return () => document.removeEventListener("visibilitychange", onVis)
  }, [])

  // Set by the backend camera offline monitor when the camera stops sending video.
  const isOffline = (camera.status || "").toLowerCase() === "offline"
  const mlLiveSrc = getMlLiveMultipartUrl(camera)
  const rawMjpegSrc = getRawMjpegUrl(camera)
  // Dashboard: clean camera only. Elsewhere: AI live feed, raw as fallback.
  const streamSrcBase = preferRaw
    ? rawMjpegSrc || mlLiveSrc
    : mlLiveSrc || rawMjpegSrc
  const streamSrc = streamSrcBase && pageVisible && !isOffline
    ? `${streamSrcBase}${streamSrcBase.includes("?") ? "&" : "?"}r=${streamRetry}`
    : null
  const usingMlAnnotated = Boolean(streamSrcBase && mlLiveSrc && streamSrcBase === mlLiveSrc)

  const exitFullscreen = useCallback(() => setIsFullscreen(false), [])

  useEffect(() => {
    return () => {
      if (retryTimer.current != null) window.clearTimeout(retryTimer.current)
    }
  }, [])

  useEffect(() => {
    // Detection JSON is optional — the live MJPEG already includes overlays.
    if (!pollMl || !mlLiveSrc || !pageVisible) return
    let cancelled = false

    const run = async () => {
      onScanStart?.()
      try {
        const result = await fetchMlLiveDetections(camera.id)
        if (cancelled) return
        const next = (result.detections || []).map((d) => ({
          class_name: d.class_name,
          label: d.label,
          confidence: d.confidence,
          bbox: d.bbox,
          alert: d.alert,
        }))
        setMlError(null)
        onDetections?.(next)
      } catch (err) {
        if (!cancelled) {
          const msg = err instanceof Error ? err.message : "ML detection failed"
          setMlError(msg)
          onMlError?.(msg)
        }
      }
    }

    void run()
    const id = window.setInterval(run, Math.max(2000, pollIntervalMs))
    return () => {
      cancelled = true
      window.clearInterval(id)
    }
  }, [camera.id, mlLiveSrc, pollMl, pollIntervalMs, onDetections, onMlError, onScanStart, pageVisible])

  useEffect(() => {
    if (!isFullscreen) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") exitFullscreen()
    }
    document.addEventListener("keydown", onKey)
    document.body.style.overflow = "hidden"
    return () => {
      document.removeEventListener("keydown", onKey)
      document.body.style.overflow = ""
    }
  }, [isFullscreen, exitFullscreen])

  return (
    <div
      className={cn(
        "flex flex-col",
        isFullscreen &&
        "fixed inset-0 z-[250] flex h-[100dvh] max-h-[100dvh] w-full flex-col bg-black",
        className
      )}
    >
      <div
        className={cn(
          "relative aspect-video w-full overflow-hidden bg-black",
          isFullscreen && "min-h-0 flex-1 aspect-auto"
        )}
      >
        {isOffline ? (
          <div className="flex h-full min-h-[120px] flex-col items-center justify-center gap-2 bg-neutral-950 px-4 text-center">
            <WifiOff className="h-8 w-8 text-red-500" aria-hidden />
            <span className="rounded bg-red-600 px-2 py-0.5 text-xs font-bold uppercase tracking-widest text-white">
              Offline
            </span>
            <span className="text-sm font-medium text-white/90">This camera is offline</span>
            <span className="text-xs text-white/60">No video is coming from this camera. Administrators have been alerted.</span>
          </div>
        ) : streamSrc ? (
          <img
            key={`${streamSrcBase}-${streamRetry}`}
            src={streamSrc}
            alt={camera.name}
            decoding="async"
            className={cn("h-full w-full", fill && !isFullscreen ? "object-fill" : "object-contain")}
            onLoad={() => setStreamError(null)}
            onError={() => {
              if (retryTimer.current != null) window.clearTimeout(retryTimer.current)
              if (streamRetry < 12) {
                retryTimer.current = window.setTimeout(() => {
                  setStreamRetry((n) => n + 1)
                }, 4000)
                return
              }
              setStreamError(
                usingMlAnnotated
                  ? "ML stream failed — ensure ML service is running."
                  : "Cannot load stream — verify camera / ML service."
              )
            }}
          />
        ) : (
          <div className="flex h-full min-h-[120px] items-center justify-center px-4 text-center text-sm text-muted-foreground">
            Configure an NVR channel for this camera in Camera Management.
          </div>
        )}

        <div className="absolute top-2 left-2 z-10 flex max-w-[70%] flex-wrap gap-1">
          <Badge variant="secondary" className="text-xs">
            {camera.name}
          </Badge>
          {isOffline ? (
            <Badge className="bg-red-600 text-xs hover:bg-red-600">Offline</Badge>
          ) : (
            streamSrc && <Badge className="bg-[#3b82f6] text-xs">Live</Badge>
          )}
        </div>

        {showFullscreenButton && (
          <Button
            type="button"
            size="icon"
            variant="ghost"
            className="absolute top-2 right-2 z-20 h-8 w-8 bg-black/55 text-white hover:bg-black/75 hover:text-white"
            onClick={() => (isFullscreen ? exitFullscreen() : setIsFullscreen(true))}
            title={isFullscreen ? "Exit full screen (Esc)" : "View full screen"}
            aria-label={isFullscreen ? "Exit full screen" : "View full screen"}
          >
            {isFullscreen ? <Minimize2 className="h-4 w-4" /> : <Maximize2 className="h-4 w-4" />}
          </Button>
        )}

        {showBrandLogo && <StreamBrandMarks />}

        {(streamError || mlError) && (
          <p className="absolute bottom-10 left-1 right-1 z-10 truncate rounded bg-black/60 px-1 text-[10px] text-amber-300">
            {streamError || mlError}
          </p>
        )}
      </div>

      {isFullscreen && (
        <div className="shrink-0 border-t border-white/10 bg-black/90 px-4 py-2 text-center text-xs text-white/80">
          {camera.name}
          {" · "}
          {cameraSourceLabel(camera)}
          {" · "}
          Press Esc or tap minimize to exit
        </div>
      )}
    </div>
  )
}
