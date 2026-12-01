"use client"

import { useRef, useState, useEffect, useCallback } from "react"
import { Button } from "@/components/ui/button"
import { Camera, Video, VideoOff, AlertCircle } from "lucide-react"
import { cn, getCameraErrorMessage, requestUserMedia } from "@/lib/utils"
import { detectFacesInVideo, preloadHumanFaceModel, type LiveFace } from "@/lib/human-face-validation"

/** Frames in a row with one clear face before the photo is taken (~1 s at the scan rate). */
const AUTO_STABLE_FRAMES = 3
const AUTO_SCAN_MS = 300
/** Pause after a photo so the person can turn to the next pose. */
const AUTO_COOLDOWN_MS = 3000
/** Show the manual "Capture photo" button if no face is found for this long. */
const AUTO_MANUAL_AFTER_MS = 10000
/** A face narrower than this share of the frame is too far away. */
const AUTO_MIN_FACE_WIDTH = 0.12

type AutoStatus = "loading" | "searching" | "multiple" | "far" | "hold" | "cooldown" | "manual"

const AUTO_STATUS_TEXT: Record<AutoStatus, string> = {
  loading: "Getting face detection ready…",
  searching: "Looking for a face…",
  multiple: "Only one person in the frame",
  far: "Move closer to the camera",
  hold: "Face found. Hold still…",
  cooldown: "Photo taken. Get ready for the next pose…",
  manual: "Face detection is not available. Use Capture photo.",
}

interface CameraCaptureProps {
  onCapture: (file: File) => void
  onCancel?: () => void
  title?: string
  description?: string
  /** Keep the camera running after each capture (take several photos in a row). */
  keepOpen?: boolean
  /** Turn the camera on as soon as this is shown (no "Start camera" click). */
  autoStart?: boolean
  /**
   * Take the photo by itself once one clear face is held still in the frame. The manual
   * "Capture photo" button only shows if face detection fails or finds nothing for a while, and
   * "Stop camera" also closes the panel (one button instead of Stop + Cancel).
   */
  autoCapture?: boolean
  /** While the camera is on, show one "Stop camera" button that also closes (no separate Cancel). */
  singleStopButton?: boolean
}

/** Captures a photo from the device camera and returns it as a File (JPEG). */
export function CameraCapture({ onCapture, onCancel, title = "Capture from camera", description, keepOpen = false, autoStart = false, autoCapture = false, singleStopButton = false }: CameraCaptureProps) {
  const videoRef = useRef<HTMLVideoElement>(null)
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const [stream, setStream] = useState<MediaStream | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [isLoading, setIsLoading] = useState(false)
  const [autoStatus, setAutoStatus] = useState<AutoStatus>("loading")
  const [autoFace, setAutoFace] = useState<LiveFace | null>(null)
  const [showManualCapture, setShowManualCapture] = useState(!autoCapture)

  const stopCamera = useCallback(() => {
    if (stream) {
      stream.getTracks().forEach((t) => t.stop())
      setStream(null)
    }
  }, [stream])

  useEffect(() => {
    return () => stopCamera()
  }, [stopCamera])

  useEffect(() => {
    const video = videoRef.current
    if (!video || !stream) return
    video.srcObject = stream
    video.play().catch(() => setError("Could not play video"))
  }, [stream])

  const videoConstraints: MediaStreamConstraints = {
    video: { facingMode: "user", width: { ideal: 1920 }, height: { ideal: 1080 } },
    audio: false,
  }

  // Start on mount when asked. A stream that arrives after unmount (e.g. React StrictMode's
  // double mount) is stopped so the camera light does not stay on.
  useEffect(() => {
    if (!autoStart) return
    let cancelled = false
    setError(null)
    setIsLoading(true)
    requestUserMedia(videoConstraints)
      .then((mediaStream) => {
        if (cancelled) mediaStream.getTracks().forEach((t) => t.stop())
        else setStream(mediaStream)
      })
      .catch((err) => {
        if (!cancelled) setError(getCameraErrorMessage(err))
      })
      .finally(() => {
        if (!cancelled) setIsLoading(false)
      })
    return () => {
      cancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoStart])

  const startCamera = async () => {
    setError(null)
    setIsLoading(true)
    try {
      const mediaStream = await requestUserMedia(videoConstraints)
      setStream(mediaStream)
    } catch (err) {
      setError(getCameraErrorMessage(err))
    } finally {
      setIsLoading(false)
    }
  }

  const handleCapture = () => {
    const video = videoRef.current
    const canvas = canvasRef.current
    if (!video || !stream || !canvas) return
    const ctx = canvas.getContext("2d")
    if (!ctx || !video.videoWidth || !video.videoHeight) {
      setError("Camera not ready. Wait a moment and try again.")
      return
    }
    canvas.width = video.videoWidth
    canvas.height = video.videoHeight
    ctx.drawImage(video, 0, 0)
    canvas.toBlob(
      (blob) => {
        if (!blob) return
        const file = new File([blob], "capture.jpg", { type: "image/jpeg" })
        if (!keepOpen) stopCamera()
        onCapture(file)
      },
      "image/jpeg",
      0.98
    )
  }

  const captureRef = useRef(handleCapture)
  captureRef.current = handleCapture

  useEffect(() => {
    if (autoCapture) preloadHumanFaceModel()
  }, [autoCapture])

  // Auto-capture: scan the live video and take the photo once one face is held still.
  useEffect(() => {
    if (!autoCapture || !stream) return
    let stopped = false
    let timer: ReturnType<typeof setTimeout> | undefined
    let stable = 0
    let cooldownUntil = 0
    let searchingSince = Date.now()
    setAutoStatus("loading")
    setAutoFace(null)

    const tick = async () => {
      if (stopped) return
      const now = Date.now()
      const video = videoRef.current
      if (now < cooldownUntil) {
        setAutoStatus("cooldown")
        setAutoFace(null)
      } else if (video && video.readyState >= 2) {
        let faces: LiveFace[]
        try {
          faces = await detectFacesInVideo(video)
        } catch {
          if (stopped) return
          setAutoStatus("manual")
          setAutoFace(null)
          setShowManualCapture(true)
          return
        }
        if (stopped) return
        const face = faces.length === 1 ? faces[0] : null
        setAutoFace(face)
        if (face && face.box.width >= AUTO_MIN_FACE_WIDTH) {
          stable += 1
          setAutoStatus("hold")
          if (stable >= AUTO_STABLE_FRAMES) {
            stable = 0
            captureRef.current()
            cooldownUntil = Date.now() + AUTO_COOLDOWN_MS
            searchingSince = cooldownUntil
          }
        } else {
          stable = 0
          setAutoStatus(faces.length > 1 ? "multiple" : face ? "far" : "searching")
          if (Date.now() - searchingSince > AUTO_MANUAL_AFTER_MS) setShowManualCapture(true)
        }
      }
      timer = setTimeout(tick, AUTO_SCAN_MS)
    }
    timer = setTimeout(tick, AUTO_SCAN_MS)
    return () => {
      stopped = true
      if (timer) clearTimeout(timer)
    }
  }, [autoCapture, stream])

  const stopAndClose = () => {
    stopCamera()
    onCancel?.()
  }

  return (
    <div className="space-y-4">
      {title && <h3 className="font-semibold">{title}</h3>}
      {description && <p className="text-sm text-muted-foreground">{description}</p>}
      {error && (
        <div className="flex items-center gap-2 rounded-md border border-destructive/50 bg-destructive/10 px-3 py-2 text-sm text-destructive">
          <AlertCircle className="h-4 w-4 shrink-0" />
          {error}
        </div>
      )}

      <div className="relative rounded-lg overflow-hidden bg-black aspect-video">
        {stream ? (
          <>
            <video ref={videoRef} className="w-full h-full object-cover" playsInline muted />
            <canvas ref={canvasRef} className="hidden" />
            {autoCapture && autoFace && (
              <div
                className={cn(
                  "pointer-events-none absolute rounded-md border-2 transition-all duration-200",
                  autoStatus === "hold" ? "border-emerald-400" : "border-amber-400"
                )}
                style={{
                  left: `${autoFace.box.x * 100}%`,
                  top: `${autoFace.box.y * 100}%`,
                  width: `${autoFace.box.width * 100}%`,
                  height: `${autoFace.box.height * 100}%`,
                }}
              />
            )}
            {autoCapture && (
              <div
                className={cn(
                  "absolute inset-x-2 bottom-2 rounded-md px-2 py-1 text-center text-xs font-medium text-white",
                  autoStatus === "hold" || autoStatus === "cooldown" ? "bg-emerald-600/85" : "bg-black/65"
                )}
              >
                {AUTO_STATUS_TEXT[autoStatus]}
              </div>
            )}
          </>
        ) : (
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 text-white/80">
            <Camera className="h-12 w-12" />
            <span className="text-sm">Camera off</span>
          </div>
        )}
      </div>

      <div className="flex flex-wrap gap-2">
        {!stream ? (
          <Button type="button" onClick={startCamera} disabled={isLoading}>
            {isLoading ? "Opening…" : (
              <>
                <Video className="h-4 w-4 mr-2" />
                Start camera
              </>
            )}
          </Button>
        ) : (
          <>
            {showManualCapture && (
              <Button type="button" onClick={handleCapture} className="bg-[#3b82f6] hover:bg-[#2563eb] text-white">
                <Camera className="h-4 w-4 mr-2" />
                Capture photo
              </Button>
            )}
            <Button type="button" variant="outline" onClick={autoCapture || singleStopButton ? stopAndClose : stopCamera}>
              <VideoOff className="h-4 w-4 mr-2" />
              Stop camera
            </Button>
          </>
        )}
        {onCancel && !((autoCapture || singleStopButton) && stream) && (
          <Button type="button" variant="ghost" onClick={onCancel}>
            Cancel
          </Button>
        )}
      </div>
    </div>
  )
}
