import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from "react"
import { withUrlToken } from "@/lib/api"
import { cn } from "@/lib/utils"

export type MsePlayerHandle = {
  videoElement: () => HTMLVideoElement | null
}

type MsePlayerProps = {
  /** Hub ticket URL, e.g. /api/ops/servers/2/mse/?stream_key=cam-12 → {"ws_path": "/go2rtc/api/ws?..."} */
  ticketUrl: string
  className?: string
  onPlaying?: () => void
  /** afterPlay = the stream had been playing and then dropped (worth reconnecting). */
  onError?: (message: string, afterPlay: boolean) => void
  restartKey?: number
  /** Fail if no picture within this many ms. */
  connectTimeoutMs?: number
  /** Fail if no data arrives for this many ms while playing. */
  stallTimeoutMs?: number
}

// Same list go2rtc's own player (video-rtc.js) offers; video only — the wall is muted.
const VIDEO_CODECS = ["avc1.640029", "avc1.64002A", "avc1.640033", "hvc1.1.6.L153.B0"]
const HEVC_PROBE = 'video/mp4; codecs="hvc1.1.6.L153.B0"'

/** True when this browser can decode H.265 through Media Source Extensions (Chrome/Edge + GPU). */
export function browserSupportsHevcMse(): boolean {
  return typeof window !== "undefined" && "MediaSource" in window && MediaSource.isTypeSupported(HEVC_PROBE)
}

/**
 * Main-stream wall player: NVR RTSP (H.265, untouched) → go2rtc fMP4 → WebSocket → MSE.
 * The browser decodes on its GPU, like the NVR's own monitor; the server does no transcoding.
 */
export const MsePlayer = forwardRef<MsePlayerHandle, MsePlayerProps>(function MsePlayer(
  {
    ticketUrl,
    className,
    onPlaying,
    onError,
    restartKey = 0,
    connectTimeoutMs = 20000,
    stallTimeoutMs = 15000,
  },
  ref,
) {
  const videoRef = useRef<HTMLVideoElement | null>(null)
  const [status, setStatus] = useState<"connecting" | "live" | "error">("connecting")
  const onPlayingRef = useRef(onPlaying)
  const onErrorRef = useRef(onError)
  onPlayingRef.current = onPlaying
  onErrorRef.current = onError

  useImperativeHandle(ref, () => ({ videoElement: () => videoRef.current }))

  useEffect(() => {
    const video = videoRef.current
    if (!video || !ticketUrl) return
    let cancelled = false
    let playing = false
    let ws: WebSocket | null = null
    let lastData = Date.now()
    const ac = new AbortController()
    const ms = new MediaSource()
    const objectUrl = URL.createObjectURL(ms)

    const fail = (message: string) => {
      if (cancelled) return
      cancelled = true
      setStatus("error")
      onErrorRef.current?.(message, playing)
    }

    const connectTimer = window.setTimeout(() => {
      if (!playing) fail("No picture from camera")
    }, Math.max(5000, connectTimeoutMs))
    const stallTimer = window.setInterval(() => {
      if (playing && Date.now() - lastData > stallTimeoutMs) fail("Stream stalled")
    }, 2000)

    const onVideoPlaying = () => {
      if (cancelled || playing) return
      playing = true
      setStatus("live")
      onPlayingRef.current?.()
    }
    video.addEventListener("playing", onVideoPlaying)

    let sb: SourceBuffer | null = null
    const queue: ArrayBuffer[] = []

    const pump = () => {
      if (!sb || sb.updating || cancelled) return
      const next = queue.shift()
      if (next) {
        try {
          sb.appendBuffer(next)
        } catch {
          fail("Video decoder rejected the stream")
        }
        return
      }
      // Stay at the live edge and keep only a few seconds buffered.
      const b = sb.buffered
      if (!b.length) return
      const end = b.end(b.length - 1)
      const start = b.start(0)
      if (video.currentTime < start || end - video.currentTime > 1.5) video.currentTime = Math.max(start, end - 0.3)
      video.playbackRate = end - video.currentTime > 0.6 ? 1.1 : 1
      if (video.currentTime - start > 10) {
        try {
          sb.remove(start, video.currentTime - 4)
        } catch {
          /* removal is best-effort */
        }
      }
    }

    const openSocket = async () => {
      let wsPath = ""
      try {
        const res = await fetch(withUrlToken(ticketUrl), { signal: ac.signal, cache: "no-store" })
        if (!res.ok) {
          let detail = `HTTP ${res.status}`
          try {
            const data = await res.json()
            if (data?.detail) detail = String(data.detail)
          } catch {
            /* not JSON */
          }
          throw new Error(detail)
        }
        wsPath = String((await res.json())?.ws_path || "")
        if (!wsPath) throw new Error("No stream path")
      } catch (err) {
        if (!(err instanceof DOMException && err.name === "AbortError")) {
          fail(err instanceof Error ? err.message : "Stream ticket failed")
        }
        return
      }
      if (cancelled) return

      const scheme = window.location.protocol === "https:" ? "wss:" : "ws:"
      ws = new WebSocket(`${scheme}//${window.location.host}${wsPath}`)
      ws.binaryType = "arraybuffer"
      ws.onopen = () => {
        const codecs = VIDEO_CODECS.filter((c) => MediaSource.isTypeSupported(`video/mp4; codecs="${c}"`))
        ws?.send(JSON.stringify({ type: "mse", value: codecs.join(",") }))
      }
      ws.onmessage = (ev) => {
        if (cancelled) return
        lastData = Date.now()
        if (typeof ev.data !== "string") {
          queue.push(ev.data as ArrayBuffer)
          pump()
          return
        }
        let msg: { type?: string; value?: string }
        try {
          msg = JSON.parse(ev.data)
        } catch {
          return
        }
        if (msg.type === "error") {
          fail(String(msg.value || "go2rtc error"))
        } else if (msg.type === "mse" && msg.value && !sb) {
          if (!MediaSource.isTypeSupported(msg.value)) {
            fail(`This browser cannot decode ${msg.value}`)
            return
          }
          try {
            sb = ms.addSourceBuffer(msg.value)
            sb.mode = "segments"
            sb.addEventListener("updateend", pump)
          } catch {
            fail("Could not start the video decoder")
          }
        }
      }
      ws.onclose = () => fail("Stream connection closed")
      ws.onerror = () => fail("Stream connection failed")
    }

    ms.addEventListener("sourceopen", () => void openSocket(), { once: true })
    video.src = objectUrl
    void video.play().catch(() => {
      /* muted autoplay is allowed; play resumes once data arrives */
    })

    return () => {
      cancelled = true
      window.clearTimeout(connectTimer)
      window.clearInterval(stallTimer)
      video.removeEventListener("playing", onVideoPlaying)
      ac.abort()
      if (ws) {
        ws.onclose = null
        ws.onerror = null
        ws.onmessage = null
        ws.close()
      }
      video.removeAttribute("src")
      video.load()
      URL.revokeObjectURL(objectUrl)
    }
  }, [ticketUrl, restartKey, connectTimeoutMs, stallTimeoutMs])

  return (
    <video
      ref={videoRef}
      className={cn("h-full w-full bg-black object-contain", className)}
      autoPlay
      playsInline
      muted
      data-status={status}
    />
  )
})
