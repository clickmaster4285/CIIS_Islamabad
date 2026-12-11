import { useEffect, useMemo, useRef, useState } from "react"
import { useQuery } from "@tanstack/react-query"
import { AlertTriangle, Camera, Clock, Download, HardDrive, ImagePlus, Loader2, ScanSearch, Square } from "lucide-react"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Button } from "@/components/ui/button"
import { Label } from "@/components/ui/label"
import { Input } from "@/components/ui/input"
import { Badge } from "@/components/ui/badge"
import { Checkbox } from "@/components/ui/checkbox"
import { Progress } from "@/components/ui/progress"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { toast } from "@/hooks/use-toast"
import { fetchCameras, fetchNvrs, resolveMediaUrl } from "@/lib/cameras-api"
import {
  cancelNvrSearch,
  fetchNvrSearchJob,
  fetchNvrSearchLimits,
  startNvrVideoSearch,
  type NvrSearchJob,
  type NvrSearchResult,
} from "@/lib/ml-api"

const CLIP_OPTIONS = ["2", "3", "4", "5"] as const
const JOB_KEY = "find-in-video:nvr-job"
const PRESETS = [
  { label: "Last 15 min", minutes: 15 },
  { label: "Last 1 h", minutes: 60 },
  { label: "Last 4 h", minutes: 240 },
] as const

const pad = (n: number) => String(n).padStart(2, "0")
const toDateInput = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
const toTimeInput = (d: Date) => `${pad(d.getHours())}:${pad(d.getMinutes())}`

/** Local "YYYY-MM-DDTHH:MM" window; an end time before the start time means the next day. */
function buildWindow(date: string, from: string, to: string): { start: string; end: string; hours: number } | null {
  if (!date || !from || !to) return null
  const start = new Date(`${date}T${from}`)
  const end = new Date(`${date}T${to}`)
  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) return null
  if (end <= start) end.setDate(end.getDate() + 1)
  const fmt = (d: Date) => `${toDateInput(d)}T${toTimeInput(d)}`
  return { start: fmt(start), end: fmt(end), hours: (end.getTime() - start.getTime()) / 3_600_000 }
}

function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds || 0))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  if (h) return `${h} h ${m} min`
  if (m) return `${m} min`
  return `${s} s`
}

function formatWhen(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString([], { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit" })
}

const formatScore = (score: number) => `${Math.round(Math.max(0, Math.min(1, score || 0)) * 100)}%`

export function NvrRecordingSearch() {
  const now = useMemo(() => new Date(), [])
  const [imageFile, setImageFile] = useState<File | null>(null)
  const [nvrId, setNvrId] = useState<string>("")
  const [cameraFilter, setCameraFilter] = useState("")
  const [selected, setSelected] = useState<Set<number>>(new Set())
  const [date, setDate] = useState(toDateInput(now))
  const [fromTime, setFromTime] = useState(toTimeInput(new Date(now.getTime() - 60 * 60_000)))
  const [toTime, setToTime] = useState(toTimeInput(now))
  const [clipSeconds, setClipSeconds] = useState("4")
  const [job, setJob] = useState<NvrSearchJob | null>(null)
  const [starting, setStarting] = useState(false)
  const pollRef = useRef<number | null>(null)

  const imagePreview = useMemo(() => (imageFile ? URL.createObjectURL(imageFile) : ""), [imageFile])
  useEffect(() => () => { if (imagePreview) URL.revokeObjectURL(imagePreview) }, [imagePreview])

  const limitsQuery = useQuery({ queryKey: ["nvr-search-limits"], queryFn: fetchNvrSearchLimits, staleTime: 300_000 })
  const nvrsQuery = useQuery({ queryKey: ["nvrs"], queryFn: () => fetchNvrs() })
  const camerasQuery = useQuery({
    queryKey: ["cameras", "nvr", nvrId],
    queryFn: () => fetchCameras({ nvr: Number(nvrId) }),
    enabled: !!nvrId,
  })

  const limits = limitsQuery.data
  const supportedBrands = useMemo(() => new Set((limits?.brands ?? ["hikvision"]).map((b) => b.toLowerCase())), [limits])
  const nvrs = useMemo(() => (nvrsQuery.data ?? []).filter((n) => n.is_active), [nvrsQuery.data])
  const currentNvr = nvrs.find((n) => String(n.id) === nvrId)
  const nvrSupported = !currentNvr || supportedBrands.has(String(currentNvr.brand).toLowerCase())

  // Pick the first NVR automatically.
  useEffect(() => {
    if (!nvrId && nvrs.length) setNvrId(String(nvrs[0].id))
  }, [nvrId, nvrs])
  useEffect(() => setSelected(new Set()), [nvrId])

  const cameras = useMemo(
    () => (camerasQuery.data ?? []).filter((c) => c.is_active).sort((a, b) => a.channel - b.channel),
    [camerasQuery.data]
  )
  const visibleCameras = useMemo(() => {
    const q = cameraFilter.trim().toLowerCase()
    if (!q) return cameras
    return cameras.filter((c) => `${c.name} ${c.channel} ${c.zone}`.toLowerCase().includes(q))
  }, [cameras, cameraFilter])

  const range = buildWindow(date, fromTime, toTime)
  const cameraHours = range ? range.hours * selected.size : 0
  const problems: string[] = []
  if (limits && range) {
    if (range.hours > limits.max_hours + 1e-6) problems.push(`Search at most ${limits.max_hours} hours at a time.`)
    if (selected.size > limits.max_cameras) problems.push(`Select at most ${limits.max_cameras} cameras.`)
    if (selected.size && cameraHours > limits.max_camera_hours + 1e-6)
      problems.push(
        `${selected.size} cameras × ${range.hours.toFixed(range.hours % 1 ? 1 : 0)} h is too much video — keep cameras × hours at or below ${limits.max_camera_hours}.`
      )
  }
  if (range && new Date(range.start) > new Date()) problems.push("Start time is in the future.")

  const running = job != null && (job.status === "queued" || job.status === "running")
  const result: NvrSearchResult | undefined = job?.result

  const stopPolling = () => {
    if (pollRef.current != null) globalThis.clearTimeout(pollRef.current)
    pollRef.current = null
  }

  const poll = (jobId: string) => {
    stopPolling()
    const tick = async () => {
      try {
        const row = await fetchNvrSearchJob(jobId)
        setJob(row)
        if (row.status === "queued" || row.status === "running") {
          pollRef.current = globalThis.setTimeout(tick, 2500) as unknown as number
          return
        }
        sessionStorage.removeItem(JOB_KEY)
        if (row.status === "error") {
          toast({ title: "Search failed", description: row.error || row.message || "Search failed.", variant: "destructive" })
        } else {
          const n = row.result?.segments?.length ?? 0
          toast({
            title: row.cancelled ? "Search stopped" : n ? `Found ${n} match${n === 1 ? "" : "es"}` : "No match found",
            description: n ? "Matches are listed by time." : "Try a clearer photo, another time range or more cameras.",
          })
        }
      } catch (err) {
        if (err instanceof Error && /not found/i.test(err.message)) {
          sessionStorage.removeItem(JOB_KEY)
          setJob(null)
          return
        }
        pollRef.current = globalThis.setTimeout(tick, 5000) as unknown as number
      }
    }
    void tick()
  }

  // Resume a search that was running when the page was left.
  useEffect(() => {
    const saved = sessionStorage.getItem(JOB_KEY)
    if (saved) poll(saved)
    return stopPolling
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const applyPreset = (minutes: number) => {
    const end = new Date()
    const start = new Date(end.getTime() - minutes * 60_000)
    setDate(toDateInput(start))
    setFromTime(toTimeInput(start))
    setToTime(toTimeInput(end))
  }

  const toggleCamera = (id: number, on: boolean) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (on) next.add(id)
      else next.delete(id)
      return next
    })
  }

  const selectAllVisible = () => {
    const max = limits?.max_cameras ?? 16
    setSelected((prev) => {
      const next = new Set(prev)
      for (const c of visibleCameras) {
        if (next.size >= max) break
        next.add(c.id)
      }
      return next
    })
  }

  const runSearch = async () => {
    if (!imageFile) {
      toast({ title: "Add a photo", description: "Choose a photo of the person or object to find.", variant: "destructive" })
      return
    }
    if (!selected.size) {
      toast({ title: "Pick cameras", description: "Select at least one camera.", variant: "destructive" })
      return
    }
    if (!range || problems.length) {
      toast({ title: "Check the time range", description: problems[0] || "Choose a date and time range.", variant: "destructive" })
      return
    }
    setStarting(true)
    try {
      const started = await startNvrVideoSearch(imageFile, {
        cameraIds: [...selected],
        start: range.start,
        end: range.end,
        clipSeconds: Number(clipSeconds) || 4,
      })
      setJob(started)
      sessionStorage.setItem(JOB_KEY, started.job_id)
      poll(started.job_id)
    } catch (err) {
      toast({
        title: "Could not start the search",
        description: err instanceof Error ? err.message : "Search failed.",
        variant: "destructive",
      })
    } finally {
      setStarting(false)
    }
  }

  const stopSearch = async () => {
    if (!job?.job_id) return
    try {
      await cancelNvrSearch(job.job_id)
      setJob({ ...job, message: "Stopping…" })
    } catch (err) {
      toast({ title: "Could not stop", description: err instanceof Error ? err.message : "", variant: "destructive" })
    }
  }

  const segments = result?.segments ?? []

  return (
    <div className="grid gap-6 lg:grid-cols-[minmax(0,400px)_1fr]">
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <HardDrive className="h-4 w-4" />
            Search NVR recordings
          </CardTitle>
          <CardDescription>
            Upload a photo, pick cameras and a time range. Recordings are pulled from the NVR and searched piece by piece.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div>
            <Label className="text-sm">Photo to find</Label>
            <Input type="file" accept="image/*" className="mt-1" disabled={running}
              onChange={(e) => setImageFile(e.target.files?.[0] || null)} />
            {imagePreview ? (
              <img src={imagePreview} alt="Query" className="mt-2 h-32 w-full rounded-md border bg-muted object-contain" />
            ) : (
              <div className="mt-2 flex h-24 items-center justify-center rounded-md border border-dashed text-xs text-muted-foreground">
                <ImagePlus className="mr-2 h-4 w-4" />
                Face, full body, vehicle or bag
              </div>
            )}
          </div>

          <div>
            <Label className="text-sm">NVR</Label>
            <Select value={nvrId} onValueChange={setNvrId} disabled={running}>
              <SelectTrigger className="mt-1">
                <SelectValue placeholder={nvrsQuery.isLoading ? "Loading…" : "Select NVR"} />
              </SelectTrigger>
              <SelectContent>
                {nvrs.map((n) => (
                  <SelectItem key={n.id} value={String(n.id)}>
                    {n.name} · {n.ip_address} ({n.brand_label || n.brand})
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            {!nvrSupported ? (
              <p className="mt-1 text-xs text-destructive">
                Recording search is available for {[...supportedBrands].join(", ")} NVRs only.
              </p>
            ) : null}
          </div>

          <div>
            <div className="flex items-center justify-between">
              <Label className="text-sm">
                Cameras <span className="text-muted-foreground">({selected.size} selected)</span>
              </Label>
              <div className="flex gap-2">
                <Button type="button" variant="ghost" size="sm" className="h-7 px-2 text-xs" onClick={selectAllVisible}
                  disabled={running || !visibleCameras.length}>
                  Select all
                </Button>
                <Button type="button" variant="ghost" size="sm" className="h-7 px-2 text-xs" onClick={() => setSelected(new Set())}
                  disabled={running || !selected.size}>
                  Clear
                </Button>
              </div>
            </div>
            <Input placeholder="Filter cameras…" value={cameraFilter} onChange={(e) => setCameraFilter(e.target.value)}
              className="mt-1 h-8" />
            <div className="mt-2 max-h-56 space-y-1 overflow-y-auto rounded-md border p-2">
              {camerasQuery.isLoading ? (
                <p className="p-2 text-xs text-muted-foreground">Loading cameras…</p>
              ) : visibleCameras.length === 0 ? (
                <p className="p-2 text-xs text-muted-foreground">No cameras on this NVR.</p>
              ) : (
                visibleCameras.map((c) => (
                  <label key={c.id} className="flex cursor-pointer items-center gap-2 rounded px-1 py-1 text-sm hover:bg-muted">
                    <Checkbox checked={selected.has(c.id)} disabled={running}
                      onCheckedChange={(v) => toggleCamera(c.id, v === true)} />
                    <span className="truncate">{c.name}</span>
                    <span className="ml-auto shrink-0 text-xs text-muted-foreground">Ch {c.channel}</span>
                  </label>
                ))
              )}
            </div>
          </div>

          <div className="space-y-2">
            <Label className="text-sm">Date and time</Label>
            <Input type="date" value={date} max={toDateInput(new Date())} onChange={(e) => setDate(e.target.value)} disabled={running} />
            <div className="grid grid-cols-2 gap-2">
              <div>
                <span className="text-xs text-muted-foreground">From</span>
                <Input type="time" value={fromTime} onChange={(e) => setFromTime(e.target.value)} disabled={running} />
              </div>
              <div>
                <span className="text-xs text-muted-foreground">To</span>
                <Input type="time" value={toTime} onChange={(e) => setToTime(e.target.value)} disabled={running} />
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              {PRESETS.map((p) => (
                <Button key={p.label} type="button" variant="outline" size="sm" className="h-7 text-xs"
                  onClick={() => applyPreset(p.minutes)} disabled={running}>
                  {p.label}
                </Button>
              ))}
            </div>
            {range ? (
              <p className="text-xs text-muted-foreground">
                {formatDuration(range.hours * 3600)}
                {range.end.slice(0, 10) !== range.start.slice(0, 10) ? " (ends the next day)" : ""}
                {selected.size ? ` · ${selected.size} camera${selected.size === 1 ? "" : "s"}` : ""}
                {limits ? ` · limit ${limits.max_camera_hours} camera-hours` : ""}
              </p>
            ) : null}
            {problems.map((p) => (
              <p key={p} className="text-xs text-destructive">{p}</p>
            ))}
          </div>

          <div>
            <Label className="text-sm">Clip length</Label>
            <Select value={clipSeconds} onValueChange={setClipSeconds} disabled={running}>
              <SelectTrigger className="mt-1 w-32">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {CLIP_OPTIONS.map((sec) => (
                  <SelectItem key={sec} value={sec}>{sec} seconds</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          {running ? (
            <div className="space-y-2">
              <Progress value={job?.progress ?? 0} className="h-2" />
              <p className="text-xs text-muted-foreground">{job?.message || "Working…"} ({job?.progress ?? 0}%)</p>
              <Button variant="outline" className="w-full" onClick={() => void stopSearch()}>
                <Square className="mr-2 h-4 w-4" />
                Stop search
              </Button>
              <p className="text-xs text-muted-foreground">
                You can leave this page; the search keeps running and resumes here when you come back.
              </p>
            </div>
          ) : (
            <Button className="w-full" onClick={() => void runSearch()}
              disabled={starting || !nvrSupported || problems.length > 0}>
              {starting ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <ScanSearch className="mr-2 h-4 w-4" />}
              Search recordings
            </Button>
          )}
        </CardContent>
      </Card>

      <div className="space-y-4">
        {!result && !running ? (
          <Card>
            <CardContent className="py-16 text-center text-sm text-muted-foreground">
              Choose a photo, cameras and a time range, then click Search recordings. Matches appear here with the
              camera, the real date and time, and a short clip.
            </CardContent>
          </Card>
        ) : null}

        {result?.warnings?.length ? (
          <Card className="border-amber-500/50">
            <CardContent className="space-y-1 pt-4 text-sm">
              {result.warnings.map((w) => (
                <p key={w} className="flex items-start gap-2">
                  <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-500" />
                  {w}
                </p>
              ))}
            </CardContent>
          </Card>
        ) : null}

        {result ? (
          <div className="grid gap-3 sm:grid-cols-3">
            <Card>
              <CardContent className="pt-4">
                <p className="text-xs text-muted-foreground">Matches</p>
                <p className="text-2xl font-semibold">{segments.length}</p>
              </CardContent>
            </Card>
            <Card>
              <CardContent className="pt-4">
                <p className="text-xs text-muted-foreground">Video searched</p>
                <p className="text-2xl font-semibold">
                  {formatDuration(result.scanned_seconds)}
                  <span className="text-sm font-normal text-muted-foreground"> / {formatDuration(result.recorded_seconds)}</span>
                </p>
              </CardContent>
            </Card>
            <Card>
              <CardContent className="pt-4">
                <p className="text-xs text-muted-foreground">Looking for</p>
                <div className="flex items-center gap-2">
                  {result.query?.preview_url ? (
                    <img src={resolveMediaUrl(result.query.preview_url)} alt="Query" className="h-9 w-9 rounded border object-cover" />
                  ) : null}
                  <p className="text-2xl font-semibold capitalize">{result.query?.label || "—"}</p>
                </div>
              </CardContent>
            </Card>
          </div>
        ) : null}

        {result?.cameras?.length ? (
          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-sm">Cameras</CardTitle>
            </CardHeader>
            <CardContent>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Camera</TableHead>
                    <TableHead>Recorded</TableHead>
                    <TableHead>Searched</TableHead>
                    <TableHead>Matches</TableHead>
                    <TableHead>Note</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {result.cameras.map((c) => (
                    <TableRow key={c.id}>
                      <TableCell className="font-medium">{c.name} <span className="text-xs text-muted-foreground">Ch {c.channel}</span></TableCell>
                      <TableCell>{formatDuration(c.recorded_seconds)}</TableCell>
                      <TableCell>{formatDuration(c.scanned_seconds)}</TableCell>
                      <TableCell>{c.matches}</TableCell>
                      <TableCell className="text-xs text-muted-foreground">{c.note}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </CardContent>
          </Card>
        ) : null}

        {result && !running && segments.length === 0 ? (
          <Card>
            <CardContent className="py-10 text-center text-sm text-muted-foreground">
              No matching person or object was found in these recordings.
            </CardContent>
          </Card>
        ) : null}

        {segments.map((segment, index) => {
          const clipSrc = segment.clip_url ? resolveMediaUrl(segment.clip_url) : ""
          const previewSrc = segment.preview_url ? resolveMediaUrl(segment.preview_url) : ""
          const fileName = `${segment.camera_name}-${segment.peak_at.slice(0, 19).replace(/[:T]/g, "-")}.mp4`
          return (
            <Card key={`${segment.camera_id}-${segment.peak_at}-${index}`}>
              <CardHeader className="pb-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <CardTitle className="flex items-center gap-2 text-base">
                    <Camera className="h-4 w-4" />
                    {segment.camera_name}
                    <span className="text-xs font-normal text-muted-foreground">{segment.nvr_name} · Ch {segment.channel}</span>
                  </CardTitle>
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge variant="secondary" className="gap-1">
                      <Clock className="h-3 w-3" />
                      {formatWhen(segment.peak_at)}
                    </Badge>
                    <Badge>{formatScore(segment.peak_score)}</Badge>
                    <Badge variant="outline">{segment.match_type}</Badge>
                  </div>
                </div>
                <CardDescription>{segment.hit_count} matching frame{segment.hit_count === 1 ? "" : "s"}</CardDescription>
              </CardHeader>
              <CardContent className="grid gap-3 md:grid-cols-[160px_1fr]">
                {previewSrc ? (
                  <img src={previewSrc} alt={`Match ${index + 1}`} className="h-36 w-full rounded-md border bg-muted object-cover" />
                ) : (
                  <div className="h-36 rounded-md border bg-muted" />
                )}
                <div className="min-w-0 space-y-2">
                  {clipSrc ? (
                    <video src={clipSrc} controls preload="metadata" className="w-full rounded-md border bg-black" />
                  ) : (
                    <p className="text-sm text-muted-foreground">Time marked, but a clip could not be cut (ffmpeg missing).</p>
                  )}
                  {clipSrc ? (
                    <Button asChild variant="outline" size="sm">
                      <a href={clipSrc} download={fileName}>
                        <Download className="mr-2 h-4 w-4" />
                        Download clip
                      </a>
                    </Button>
                  ) : null}
                </div>
              </CardContent>
            </Card>
          )
        })}
      </div>
    </div>
  )
}
