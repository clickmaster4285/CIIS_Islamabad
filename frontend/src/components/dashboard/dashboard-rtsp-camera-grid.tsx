import { useCallback, useEffect, useMemo, useState } from "react"
import { Link } from "react-router-dom"
import { useQuery } from "@tanstack/react-query"
import { Maximize2, Plus, RefreshCw, Replace, Video, VideoOff, X } from "lucide-react"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Button } from "@/components/ui/button"
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from "@/components/ui/command"
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { ROUTES } from "@/routes/config"
import { CameraPicture, NvrLiveVideo } from "@/components/dashboard/camera-picture"
import { MlCameraFeed } from "@/components/cameras/ml-camera-feed"
import { MlSystemStatus } from "@/components/cameras/ml-system-status"
import { useToast } from "@/hooks/use-toast"
import { cameraSourceLabel, fetchCameras, isCameraAllocated, type CameraRecord } from "@/lib/cameras-api"
import {
  GRID_SIZES,
  MAX_TILES,
  fetchDashboardCameraLayout,
  placeCamera,
  saveDashboardCameraLayout,
} from "@/lib/dashboard-cameras"
import { cn } from "@/lib/utils"
import { zoneLabel } from "@/lib/warehouse-zones"

/** Up to 2x2 plays live video; larger grids show refreshing pictures (see camera-picture.tsx). */
const MAX_LIVE_SIZE = 2
const COLUMNS: Record<number, string> = {
  1: "grid-cols-1",
  2: "grid-cols-1 sm:grid-cols-2",
  3: "grid-cols-2 sm:grid-cols-3",
  4: "grid-cols-2 sm:grid-cols-4",
}

/** No AI server is sending this camera's video, so it is taken straight from the NVR. */
const isDirect = (camera: CameraRecord) => !isCameraAllocated(camera) || isOffline(camera)
const isOffline = (camera: CameraRecord) => (camera.status || "").toLowerCase() === "offline"

function CameraPicker({
  cameras,
  selected,
  onPick,
  children,
}: {
  cameras: CameraRecord[]
  selected: number | null
  onPick: (id: number) => void
  children: React.ReactNode
}) {
  const [open, setOpen] = useState(false)
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>{children}</PopoverTrigger>
      <PopoverContent className="w-80 p-0" align="center">
        <Command>
          <CommandInput placeholder={`Search ${cameras.length} cameras by name, NVR or zone…`} />
          <CommandList>
            <CommandEmpty>No camera found.</CommandEmpty>
            <CommandGroup>
              {cameras.map((camera) => (
                <CommandItem
                  key={camera.id}
                  value={`${camera.name} ${cameraSourceLabel(camera)} ${camera.location} ${zoneLabel(camera.zone)} ${camera.id}`}
                  className={cn(camera.id === selected && "font-semibold text-[#155DFC]")}
                  onSelect={() => {
                    onPick(camera.id)
                    setOpen(false)
                  }}
                >
                  <div className="min-w-0">
                    <p className="truncate">{camera.name}</p>
                    <p className="truncate text-xs font-normal text-muted-foreground">
                      {cameraSourceLabel(camera)}
                    </p>
                  </div>
                </CommandItem>
              ))}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}

/** The user's own camera grid: pick 1x1 to 4x4 and the camera for every tile. */
export function DashboardRtspCameraGrid() {
  const { toast } = useToast()
  const [edited, setEdited] = useState<{ size: number; slots: (number | null)[] } | null>(null)
  const [openId, setOpenId] = useState<number | null>(null)

  const layout = useQuery({
    queryKey: ["dashboard", "camera-layout"],
    queryFn: fetchDashboardCameraLayout,
    staleTime: 0,
    refetchOnWindowFocus: false,
  })
  // Every camera of every NVR, with or without an AI server. Refreshes quietly so an offline camera's tile changes without a page reload.
  const list = useQuery({
    queryKey: ["cameras", "dashboard-grid"],
    queryFn: () => fetchCameras(),
    refetchInterval: 15_000,
  })
  const { refetch } = list

  useEffect(() => {
    const reload = () => void refetch()
    window.addEventListener("camera-integration-updated", reload)
    return () => window.removeEventListener("camera-integration-updated", reload)
  }, [refetch])

  const cameras = useMemo(
    () =>
      (list.data ?? [])
        .filter((c) => c.is_active)
        .sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true })),
    [list.data]
  )
  const byId = useMemo(() => new Map(cameras.map((c) => [c.id, c])), [cameras])

  const { size, slots } = useMemo(() => {
    if (edited) return edited
    if (layout.data?.saved) return layout.data
    // Nothing set up yet: start with the first four working cameras.
    const first = [...cameras].sort((a, b) => Number(isOffline(a)) - Number(isOffline(b))).slice(0, 4)
    return { size: 2, slots: first.map((c) => c.id) }
  }, [edited, layout.data, cameras])

  const change = useCallback(
    (nextSize: number, nextSlots: (number | null)[]) => {
      const full = Array.from({ length: MAX_TILES }, (_, i) => nextSlots[i] ?? null)
      setEdited({ size: nextSize, slots: full })
      saveDashboardCameraLayout(nextSize, full).catch((error: Error) =>
        toast({ title: "Not saved", description: error.message, variant: "destructive" })
      )
    },
    [toast]
  )

  const loading = layout.isLoading || list.isLoading
  const error = (layout.error ?? (list.data ? null : list.error)) as Error | null
  const live = size <= MAX_LIVE_SIZE
  const opened = openId == null ? undefined : byId.get(openId)

  return (
    <Card>
      <CardHeader className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <CardTitle className="flex items-center gap-2">
            <Video className="h-5 w-5 text-[#3b82f6]" />
            Live Cameras
          </CardTitle>
          <MlSystemStatus className="mt-2" />
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex overflow-hidden rounded-md border" role="group" aria-label="Grid size">
            {GRID_SIZES.map((n) => (
              <button
                key={n}
                type="button"
                aria-pressed={size === n}
                disabled={loading || Boolean(error)}
                onClick={() => change(n, slots)}
                className={cn(
                  "h-8 px-3 text-sm font-medium disabled:opacity-50",
                  size === n ? "bg-[#155DFC] text-white" : "bg-background hover:bg-muted"
                )}
              >
                {n}×{n}
              </button>
            ))}
          </div>
          <Button
            variant="outline"
            size="sm"
            disabled={list.isFetching}
            onClick={() => {
              void refetch()
              if (layout.error) void layout.refetch()
            }}
          >
            <RefreshCw className={cn("mr-1 h-4 w-4", list.isFetching && "animate-spin")} />
            Refresh
          </Button>
          <Button variant="outline" size="sm" asChild>
            <Link to={ROUTES.CAMERA_MANAGEMENT}>Configure</Link>
          </Button>
        </div>
      </CardHeader>
      <CardContent>
        {loading ? (
          <p className="py-8 text-center text-sm text-muted-foreground">Loading cameras…</p>
        ) : error ? (
          <p className="py-8 text-center text-sm text-destructive">{error.message}</p>
        ) : (
          <>
            {cameras.length === 0 ? (
              <p className="mb-3 text-sm text-muted-foreground">
                No cameras yet.{" "}
                <Link to={ROUTES.CAMERA_MANAGEMENT} className="text-[#3b82f6] underline">
                  Add an NVR in Camera Management
                </Link>
              </p>
            ) : null}
            <div className={cn("grid gap-2 sm:gap-3", COLUMNS[size])}>
              {Array.from({ length: size * size }, (_, index) => {
                const id = slots[index] ?? null
                const camera = id == null ? undefined : byId.get(id)
                const pick = (next: number) => change(size, placeCamera(slots, index, next))

                if (id == null) {
                  return (
                    <CameraPicker key={`empty-${index}`} cameras={cameras} selected={null} onPick={pick}>
                      <button
                        type="button"
                        className="flex aspect-video w-full flex-col items-center justify-center gap-1 rounded-lg border-2 border-dashed text-sm text-muted-foreground hover:border-[#155DFC] hover:text-[#155DFC]"
                      >
                        <Plus className="h-6 w-6" />
                        Add camera
                      </button>
                    </CameraPicker>
                  )
                }
                return (
                  <div key={id} className="min-w-0 overflow-hidden rounded-lg border">
                    <div className="flex items-center gap-1 bg-muted/50 py-1 pl-2 pr-1">
                      <span className="min-w-0 flex-1 truncate text-xs font-medium" title={camera?.name}>
                        {camera?.name ?? "Camera not available"}
                      </span>
                      {camera && (!live || isDirect(camera)) ? (
                        <Button
                          variant="ghost"
                          size="icon"
                          className="h-6 w-6"
                          title="Open live video"
                          aria-label={`Open live video of ${camera.name}`}
                          onClick={() => setOpenId(id)}
                        >
                          <Maximize2 className="h-3.5 w-3.5" />
                        </Button>
                      ) : null}
                      <CameraPicker cameras={cameras} selected={id} onPick={pick}>
                        <Button variant="ghost" size="icon" className="h-6 w-6" title="Change camera" aria-label="Change camera">
                          <Replace className="h-3.5 w-3.5" />
                        </Button>
                      </CameraPicker>
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-6 w-6"
                        title="Remove from grid"
                        aria-label="Remove from grid"
                        onClick={() => change(size, placeCamera(slots, index, null))}
                      >
                        <X className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                    {camera && live && !isDirect(camera) ? (
                      <MlCameraFeed camera={camera} preferRaw pollMl={false} showBrandLogo={false} showFullscreenButton fill />
                    ) : (
                      <div className="aspect-video">
                        {!camera ? (
                          <div className="flex h-full flex-col items-center justify-center gap-1 bg-neutral-950 text-xs text-white/80">
                            <VideoOff className="h-5 w-5 text-red-500" />
                            Choose another camera
                          </div>
                        ) : live ? (
                          <NvrLiveVideo camera={camera} large={size === 1} />
                        ) : (
                          <CameraPicture camera={camera} direct={isDirect(camera)} />
                        )}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          </>
        )}
      </CardContent>
      <Dialog open={Boolean(opened)} onOpenChange={(open) => !open && setOpenId(null)}>
        <DialogContent className="sm:max-w-5xl">
          <DialogTitle>{opened?.name}</DialogTitle>
          <DialogDescription>{opened ? cameraSourceLabel(opened) : ""}</DialogDescription>
          {!opened ? null : isDirect(opened) ? (
            <div className="aspect-video overflow-hidden rounded-lg">
              <NvrLiveVideo camera={opened} large />
            </div>
          ) : (
            <MlCameraFeed camera={opened} preferRaw pollMl={false} showBrandLogo={false} fill />
          )}
        </DialogContent>
      </Dialog>
    </Card>
  )
}
