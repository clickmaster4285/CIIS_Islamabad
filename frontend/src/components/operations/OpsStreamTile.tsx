import { useState } from "react"
import { Loader2, Trash2 } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { withOpsStreamToken, type OpsCamera } from "@/lib/ops-central-api"

/** Live ML preview (MJPEG) of one camera, with an optional remove button. */
export function OpsStreamTile({
  camera,
  onRemove,
  removing,
}: {
  camera: OpsCamera
  onRemove?: () => void
  removing?: boolean
}) {
  const [retry, setRetry] = useState(0)
  const [error, setError] = useState(false)
  const raw = (camera.ml_live_stream_url || "").trim()
  const tokenized = raw ? withOpsStreamToken(raw) : ""
  const src = tokenized ? `${tokenized}${tokenized.includes("?") ? "&" : "?"}r=${retry}` : null

  return (
    <div className="overflow-hidden rounded-lg border border-border bg-black">
      <div className="relative aspect-video w-full">
        {src && !error ? (
          <img
            src={src}
            alt={camera.name}
            className="h-full w-full object-contain"
            onError={() => {
              setError(true)
              window.setTimeout(() => {
                setError(false)
                setRetry((n) => n + 1)
              }, 2500)
            }}
          />
        ) : (
          <div className="flex h-full items-center justify-center text-sm text-white/60">
            {error ? "Reconnecting…" : "No stream URL"}
          </div>
        )}
        <div className="absolute bottom-0 left-0 right-0 bg-gradient-to-t from-black/80 to-transparent px-3 py-2">
          <p className="truncate text-sm font-medium text-white">{camera.name}</p>
          <p className="truncate text-xs text-white/70">
            {[
              camera.display_label ||
                [camera.site_name || camera.site_code, camera.nvr_name, camera.channel != null ? `Ch ${camera.channel}` : ""]
                  .filter(Boolean)
                  .join(" · "),
              camera.code,
            ]
              .filter(Boolean)
              .join(" · ")}
          </p>
        </div>
        <Badge className="absolute top-2 right-2 bg-emerald-600/90 text-white">Live</Badge>
        {onRemove ? (
          <Button
            type="button"
            size="icon"
            variant="ghost"
            className="absolute top-2 left-2 h-8 w-8 bg-black/55 text-white hover:bg-red-700/80 hover:text-white"
            onClick={onRemove}
            disabled={removing}
            title="Remove camera"
            aria-label="Remove camera"
          >
            {removing ? <Loader2 className="h-4 w-4 animate-spin" /> : <Trash2 className="h-4 w-4" />}
          </Button>
        ) : null}
      </div>
    </div>
  )
}
