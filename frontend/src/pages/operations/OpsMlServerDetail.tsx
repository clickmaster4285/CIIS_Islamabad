"use client"

import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react"
import { Link, Navigate, useNavigate, useParams } from "react-router-dom"
import {
  ArrowLeft,
  ArrowRightLeft,
  Cpu,
  History,
  LayoutGrid,
  Loader2,
  MinusCircle,
  Pin,
  PinOff,
  PlusCircle,
  RefreshCw,
  RotateCcw,
  Search,
  ServerCrash,
  ShieldAlert,
  Video,
} from "lucide-react"
import { ModulePageLayout } from "@/components/dashboard/module-page-layout"
import { ServerLoadPanel, type LoadSample } from "@/components/operations/ServerLoadPanel"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { getStoredUser } from "@/lib/auth"
import {
  fetchCameraGpuEvents,
  fetchServerOverview,
  setCameraGpuPinned,
  type CameraGpuEvent,
  type CameraGpuEventAction,
  type ServerDetailCamera,
  type ServerOverview,
} from "@/lib/ops-central-api"
import { normalizeRole } from "@/lib/role-access"
import { ROUTES, getOpsMlServerDetailPath } from "@/routes/config"
import { cn } from "@/lib/utils"

const OVERVIEW_POLL_MS = 10000
const TREND_SAMPLES = 60 // 10 s × 60 = last 10 minutes
const HISTORY_PAGE_SIZE = 25
/** The shared TableCell is nowrap; text columns here must wrap and align to the top of the row. */
const WRAP = "whitespace-normal break-words align-top"

// ——— formatting ———

function ago(iso: string | null | undefined): string {
  if (!iso) return "—"
  const sec = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000))
  if (sec < 60) return "just now"
  if (sec < 3600) return `${Math.floor(sec / 60)} min ago`
  if (sec < 86400) return `${Math.floor(sec / 3600)} h ago`
  return `${Math.floor(sec / 86400)} d ago`
}

function when(iso: string | null | undefined): string {
  return iso ? new Date(iso).toLocaleString() : "—"
}

function Time({ iso }: { iso: string | null | undefined }) {
  return (
    <span title={when(iso)} className="block">
      <span className="block text-foreground">{ago(iso)}</span>
      <span className="block text-[11px] text-muted-foreground">{when(iso)}</span>
    </span>
  )
}

/** "GPU 93% busy · memory 7.5/8.0 GB · RAM 77%" from the numbers stored on an event. */
function metricsText(m: CameraGpuEvent["metrics"] | undefined): string {
  if (!m) return ""
  const parts: string[] = []
  if (m.gpu_util_pct != null) parts.push(`GPU ${Math.round(m.gpu_util_pct)}% busy`)
  if (m.gpu_mem_used_mb != null && m.gpu_mem_total_mb) {
    parts.push(`memory ${(m.gpu_mem_used_mb / 1024).toFixed(1)}/${(m.gpu_mem_total_mb / 1024).toFixed(1)} GB`)
  }
  if (m.host_ram_pct != null) parts.push(`RAM ${Math.round(m.host_ram_pct)}%`)
  if (m.cameras_starved != null && m.cameras_connected) parts.push(`${m.cameras_starved}/${m.cameras_connected} cams starved`)
  return parts.join(" · ")
}

const ACTION_STYLE: Record<CameraGpuEventAction, { cls: string; Icon: typeof Pin; label: string }> = {
  offloaded: { cls: "border-red-200 bg-red-50 text-red-700", Icon: MinusCircle, label: "Removed" },
  evicted: { cls: "border-orange-200 bg-orange-50 text-orange-700", Icon: MinusCircle, label: "Bumped" },
  restored: { cls: "border-emerald-200 bg-emerald-50 text-emerald-700", Icon: RotateCcw, label: "Restored" },
  assigned: { cls: "border-sky-200 bg-sky-50 text-sky-700", Icon: PlusCircle, label: "Assigned" },
  moved: { cls: "border-violet-200 bg-violet-50 text-violet-700", Icon: ArrowRightLeft, label: "Moved" },
  unassigned: { cls: "border-slate-200 bg-slate-50 text-slate-700", Icon: MinusCircle, label: "Unassigned" },
  pinned: { cls: "border-amber-200 bg-amber-50 text-amber-800", Icon: Pin, label: "Pinned" },
  unpinned: { cls: "border-slate-200 bg-slate-50 text-slate-700", Icon: PinOff, label: "Unpinned" },
}

function ActionBadge({ action }: { action: CameraGpuEventAction }) {
  const s = ACTION_STYLE[action] ?? ACTION_STYLE.unassigned
  return (
    <span className={cn("inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[11px] font-medium", s.cls)}>
      <s.Icon className="h-3 w-3" aria-hidden />
      {s.label}
    </span>
  )
}

const TRIGGER_SHORT: Record<string, string> = {
  guard_limit: "Over camera limit",
  guard_overload: "Overload measured",
  guard_crash: "Server stopped answering",
  pinned_camera: "Room for a pinned camera",
  admin: "Admin",
  auto_distribute: "Auto-distribute",
  backfill: "GPU guard",
}

function TriggerTag({ trigger, label }: { trigger: string; label?: string }) {
  const guard = trigger.startsWith("guard") || trigger === "pinned_camera"
  return (
    <span
      title={label}
      className={cn(
        "inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px]",
        guard ? "bg-orange-50 text-orange-800" : "bg-muted text-muted-foreground"
      )}
    >
      {guard ? <ShieldAlert className="h-3 w-3" aria-hidden /> : null}
      {TRIGGER_SHORT[trigger] ?? label ?? trigger}
    </span>
  )
}

function StatTile({ label, value, sub, tone }: { label: string; value: ReactNode; sub?: ReactNode; tone?: "bad" | "warn" }) {
  return (
    <div className="rounded-xl border bg-card px-4 py-3 shadow-sm">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p
        className={cn(
          "mt-1 text-2xl font-semibold tabular-nums leading-none",
          tone === "bad" && "text-red-700",
          tone === "warn" && "text-amber-700"
        )}
      >
        {value}
      </p>
      {sub ? <p className="mt-1 text-[11px] text-muted-foreground">{sub}</p> : null}
    </div>
  )
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <p className="text-[11px] uppercase tracking-wide text-muted-foreground">{label}</p>
      <div className="truncate text-sm font-medium">{children}</div>
    </div>
  )
}

function CameraCell({ cam }: { cam: ServerDetailCamera }) {
  return (
    <div className="min-w-0 break-words">
      <p className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 font-medium leading-snug">
        {cam.gpu_pinned ? <Pin className="h-3.5 w-3.5 shrink-0 fill-current text-amber-600" aria-label="Pinned" /> : null}
        <span>{cam.name || cam.code}</span>
        {cam.code && cam.name ? (
          <span className="rounded bg-muted px-1 font-mono text-[10px] font-normal text-muted-foreground">{cam.code}</span>
        ) : null}
      </p>
      <p className="mt-0.5 text-[11px] leading-snug text-muted-foreground">
        {[cam.site_code, cam.nvr_name, `Ch ${cam.channel}`].filter(Boolean).join(" · ")}
      </p>
    </div>
  )
}

// ——— page ———

export default function OpsMlServerDetailPage() {
  const { id } = useParams()
  const serverId = Number(id)
  const navigate = useNavigate()
  const isOpsAdmin = normalizeRole(getStoredUser()?.role) === "IT_SUPERADMIN"

  const [data, setData] = useState<ServerOverview | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [trend, setTrend] = useState<LoadSample[]>([])
  const [pinningId, setPinningId] = useState<number | null>(null)
  const [tab, setTab] = useState("removed")

  // latest removal event per camera (for the "Removed" tab: GPU numbers at the time)
  const [removalEvents, setRemovalEvents] = useState<Record<number, CameraGpuEvent>>({})

  // history tab
  const [history, setHistory] = useState<CameraGpuEvent[]>([])
  const [historyCount, setHistoryCount] = useState(0)
  const [historyPage, setHistoryPage] = useState(1)
  const [historyAction, setHistoryAction] = useState("all")
  const [historyTrigger, setHistoryTrigger] = useState("all")
  const [historyDays, setHistoryDays] = useState("30")
  const [historyQuery, setHistoryQuery] = useState("")
  const [historyLoading, setHistoryLoading] = useState(false)

  const loadOverview = useCallback(
    async (opts?: { quiet?: boolean }) => {
      if (!Number.isFinite(serverId)) return
      if (!opts?.quiet) setLoading(true)
      try {
        const ov = await fetchServerOverview(serverId)
        setData(ov)
        setError(null)
        const l = ov.load
        setTrend((prev) =>
          [
            ...prev,
            { t: Date.now(), gpu: l.reachable ? l.gpu?.util_pct ?? null : null, cpu: l.reachable ? l.cpu?.cpu_pct ?? null : null },
          ].slice(-TREND_SAMPLES)
        )
      } catch (e) {
        setError(e instanceof Error ? e.message : "Failed to load ML server")
      } finally {
        if (!opts?.quiet) setLoading(false)
      }
    },
    [serverId]
  )

  const loadRemovalEvents = useCallback(async () => {
    if (!Number.isFinite(serverId)) return
    try {
      const res = await fetchCameraGpuEvents({ server_id: serverId, action: "removals", page_size: 200 })
      const map: Record<number, CameraGpuEvent> = {}
      for (const e of res.results) {
        if (e.camera_id != null && e.server_id === serverId && !map[e.camera_id]) map[e.camera_id] = e
      }
      setRemovalEvents(map)
    } catch {
      /* the tab still shows the camera's stored reason */
    }
  }, [serverId])

  const loadHistory = useCallback(async () => {
    if (!Number.isFinite(serverId)) return
    setHistoryLoading(true)
    try {
      const res = await fetchCameraGpuEvents({
        server_id: serverId,
        action: historyAction === "all" ? undefined : historyAction,
        trigger: historyTrigger === "all" ? undefined : historyTrigger,
        days: historyDays === "all" ? undefined : Number(historyDays),
        q: historyQuery.trim() || undefined,
        page: historyPage,
        page_size: HISTORY_PAGE_SIZE,
      })
      setHistory(res.results)
      setHistoryCount(res.count)
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load history")
    } finally {
      setHistoryLoading(false)
    }
  }, [serverId, historyAction, historyTrigger, historyDays, historyQuery, historyPage])

  useEffect(() => {
    if (!isOpsAdmin) return
    setTrend([])
    void loadOverview()
    void loadRemovalEvents()
    const tick = window.setInterval(() => {
      if (document.visibilityState === "visible") void loadOverview({ quiet: true })
    }, OVERVIEW_POLL_MS)
    return () => window.clearInterval(tick)
  }, [isOpsAdmin, loadOverview, loadRemovalEvents])

  useEffect(() => {
    if (isOpsAdmin && tab === "history") void loadHistory()
  }, [isOpsAdmin, tab, loadHistory])

  // reset to page 1 whenever a filter changes
  useEffect(() => {
    setHistoryPage(1)
  }, [historyAction, historyTrigger, historyDays, historyQuery])

  const refreshAll = async () => {
    await Promise.all([loadOverview(), loadRemovalEvents(), tab === "history" ? loadHistory() : Promise.resolve()])
  }

  const togglePin = async (cam: ServerDetailCamera) => {
    setPinningId(cam.id)
    setError(null)
    setNotice(null)
    try {
      const res = await setCameraGpuPinned(cam.id, !cam.gpu_pinned)
      const name = cam.name || cam.code
      if (cam.gpu_pinned) setNotice(`Unpinned ${name}.`)
      else if (res.restored)
        setNotice(
          `Pinned ${name} and put it back on ${res.camera.ml_server_name}.${
            res.evicted_camera_id ? " A less important camera was moved off to make room." : ""
          }`
        )
      else setNotice(`Pinned ${name}: it will never be removed from its GPU.`)
      if (res.restore_error) setError(`Pinned, but could not put it back: ${res.restore_error}`)
      await refreshAll()
    } catch (e) {
      setError(e instanceof Error ? e.message : "Pin failed")
    } finally {
      setPinningId(null)
    }
  }

  const totalPages = Math.max(1, Math.ceil(historyCount / HISTORY_PAGE_SIZE))
  const s = data?.server
  const load = data?.load
  const stats = data?.stats
  const pinnedCount = useMemo(() => (data?.cameras || []).filter((c) => c.gpu_pinned).length, [data?.cameras])

  if (!isOpsAdmin) return <Navigate to={ROUTES.DASHBOARD} replace />
  if (!Number.isFinite(serverId)) return <Navigate to={ROUTES.OPS_ML_SERVERS} replace />

  const statusBadge = !load ? null : (
    <Badge
      variant="outline"
      className={cn(
        load.status === "ok" && "border-emerald-300 text-emerald-700",
        load.status === "busy" && "border-amber-300 text-amber-800",
        load.status === "overloaded" && "border-red-300 text-red-700",
        load.status === "unreachable" && "border-slate-300 text-slate-600"
      )}
    >
      {load.status === "ok" ? "Load normal" : load.status === "busy" ? "Load high" : load.status === "overloaded" ? "Overloaded" : "Not answering"}
    </Badge>
  )

  return (
    <ModulePageLayout
      title={s ? s.name : "ML Server"}
      description="GPU node detail: live load, the cameras it runs, and a full history of cameras removed from or added to its GPU."
      breadcrumbs={[
        { label: "Central Ops", href: ROUTES.OPS_CENTRAL },
        { label: "ML Servers", href: ROUTES.OPS_ML_SERVERS },
        { label: s?.name || "Server" },
      ]}
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => navigate(ROUTES.OPS_ML_SERVERS)}>
            <ArrowLeft className="mr-1.5 h-4 w-4" />
            All servers
          </Button>
          <Button variant="outline" size="sm" onClick={() => navigate(`${ROUTES.OPS_CAMERA_DISTRIBUTION}?server=${serverId}`)}>
            <LayoutGrid className="mr-1.5 h-4 w-4" />
            Distribution
          </Button>
          <Button variant="outline" size="sm" onClick={() => void refreshAll()} disabled={loading}>
            <RefreshCw className={cn("mr-1.5 h-4 w-4", loading && "animate-spin")} />
            Refresh
          </Button>
        </div>
      }
    >
      <div className="space-y-5">
        {error ? <div className="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-800">{error}</div> : null}
        {notice ? (
          <div className="rounded-md border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">{notice}</div>
        ) : null}

        {!data ? (
          <div className="flex items-center gap-2 py-16 text-sm text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" /> Loading server…
          </div>
        ) : (
          <>
            {/* Identity strip */}
            <Card>
              <CardContent className="grid gap-4 py-4 sm:grid-cols-2 lg:grid-cols-[2fr_2fr_1fr_1fr_1fr_auto]">
                <Fact label="GPU">
                  <span className="flex items-center gap-1.5">
                    <Cpu className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden />
                    <span className="truncate" title={s?.gpu_label}>
                      {s?.gpu_label || "Not detected"}
                    </span>
                  </span>
                </Fact>
                <Fact label="ML service">
                  <span className="font-mono text-xs" title={s?.ml_base_url}>
                    {s?.ml_base_url || "—"}
                  </span>
                </Fact>
                <Fact label="Site">{s?.site_name || s?.site_code || "Unlinked"}</Fact>
                <Fact label="Camera limit">{s?.max_cameras || "No limit"}</Fact>
                <Fact label="Last seen">
                  <span title={when(s?.last_seen_at)}>{ago(s?.last_seen_at)}</span>
                </Fact>
                <div className="flex items-center">{statusBadge}</div>
              </CardContent>
            </Card>

            {/* Headline numbers */}
            <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
              <StatTile
                label="Cameras on this GPU"
                value={
                  <>
                    {data.cameras.length}
                    {s?.max_cameras ? <span className="text-base font-normal text-muted-foreground"> / {s.max_cameras}</span> : null}
                  </>
                }
                sub={s?.max_cameras ? `${Math.max(0, s.max_cameras - data.cameras.length)} free slots` : "No camera limit set"}
              />
              <StatTile label="Pinned (protected)" value={pinnedCount} sub="Never removed by the GPU guard" />
              <StatTile
                label="Removed right now"
                value={data.offloaded.length}
                tone={data.offloaded.length ? "bad" : undefined}
                sub={data.offloaded.length ? "Detections stopped on these" : "All cameras running"}
              />
              <StatTile
                label="Removed in last 24 h"
                value={stats?.removed_24h ?? 0}
                tone={(stats?.removed_24h ?? 0) > 0 ? "warn" : undefined}
                sub={stats?.last_removal ? `Last: ${ago(stats.last_removal.created_at)}` : "No removals yet"}
              />
              <StatTile label="Restored in last 7 days" value={stats?.restored_7d ?? 0} sub={`${stats?.events_total ?? 0} events recorded`} />
            </div>

            {/* Live load + recent alerts */}
            <div className="grid gap-4 lg:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)]">
              <ServerLoadPanel load={load} limits={data.limits} history={trend} />
              <Card className="min-w-0">
                <CardHeader className="pb-2">
                  <CardTitle className="text-sm">Recent GPU alerts</CardTitle>
                </CardHeader>
                <CardContent className="space-y-2">
                  {data.alerts.length === 0 ? (
                    <p className="text-xs text-muted-foreground">No GPU load alerts for this server.</p>
                  ) : (
                    data.alerts.slice(0, 5).map((a) => (
                      <div key={a.id} className="rounded-md border px-3 py-2">
                        <div className="flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
                          <span title={when(a.created_at)}>{ago(a.created_at)}</span>
                          {!a.acknowledged ? (
                            <span className="rounded bg-red-600 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-white">New</span>
                          ) : null}
                        </div>
                        <p className="mt-0.5 text-xs leading-snug">{a.reason}</p>
                      </div>
                    ))
                  )}
                </CardContent>
              </Card>
            </div>

            {/* Cameras / removed / history */}
            <Tabs value={tab} onValueChange={setTab}>
              <TabsList>
                <TabsTrigger value="removed">
                  Removed from this GPU
                  {data.offloaded.length ? (
                    <span className="ml-1.5 rounded-full bg-red-600 px-1.5 text-[10px] font-semibold text-white">{data.offloaded.length}</span>
                  ) : null}
                </TabsTrigger>
                <TabsTrigger value="cameras">Cameras on this GPU ({data.cameras.length})</TabsTrigger>
                <TabsTrigger value="history">
                  <History className="mr-1 h-3.5 w-3.5" />
                  History
                </TabsTrigger>
              </TabsList>

              {/* Removed */}
              <TabsContent value="removed">
                <Card>
                  <CardContent className="p-0">
                    {data.offloaded.length === 0 ? (
                      <div className="px-4 py-10 text-center text-sm text-muted-foreground">
                        No cameras are removed from this GPU. All assigned cameras are running detections.
                      </div>
                    ) : (
                      <div className="overflow-x-auto">
                        <Table className="min-w-[960px] table-fixed">
                          <colgroup>
                            <col className="w-[19%]" />
                            <col className="w-[14%]" />
                            <col className="w-[30%]" />
                            <col className="w-[23%]" />
                            <col className="w-[14%]" />
                          </colgroup>
                          <TableHeader>
                            <TableRow>
                              <TableHead>Camera</TableHead>
                              <TableHead>Removed</TableHead>
                              <TableHead>Why</TableHead>
                              <TableHead>GPU at that moment</TableHead>
                              <TableHead className="text-right">Action</TableHead>
                            </TableRow>
                          </TableHeader>
                          <TableBody>
                            {data.offloaded.map((cam) => {
                              const ev = removalEvents[cam.id]
                              return (
                                <TableRow key={cam.id}>
                                  <TableCell className={WRAP}>
                                    <CameraCell cam={cam} />
                                  </TableCell>
                                  <TableCell className={cn(WRAP, "text-xs")}>
                                    <Time iso={cam.gpu_offloaded_at || ev?.created_at} />
                                  </TableCell>
                                  <TableCell className={cn(WRAP, "text-xs")}>
                                    {ev ? <TriggerTag trigger={ev.trigger} label={ev.trigger_label} /> : null}
                                    <p className="mt-1 leading-snug text-muted-foreground">{cam.gpu_offload_reason || ev?.reason || "—"}</p>
                                  </TableCell>
                                  <TableCell className={cn(WRAP, "text-xs text-muted-foreground")}>
                                    <p className="leading-snug text-foreground">{ev?.gpu_label || s?.gpu_label || "—"}</p>
                                    <p className="mt-0.5 leading-snug">{metricsText(ev?.metrics) || (ev?.trigger === "guard_limit" ? "Not measured: over the camera limit" : "—")}</p>
                                  </TableCell>
                                  <TableCell className="text-right align-top">
                                    <Button
                                      size="sm"
                                      variant="outline"
                                      disabled={pinningId === cam.id}
                                      onClick={() => void togglePin(cam)}
                                      title="Pin as important and put it back on this GPU"
                                    >
                                      {pinningId === cam.id ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Pin className="mr-1 h-4 w-4" />}
                                      Pin &amp; restore
                                    </Button>
                                  </TableCell>
                                </TableRow>
                              )
                            })}
                          </TableBody>
                        </Table>
                      </div>
                    )}
                  </CardContent>
                </Card>
                {data.offloaded.length ? (
                  <p className="mt-2 text-xs text-muted-foreground">
                    "Pin &amp; restore" marks the camera important and puts it back; if the GPU is full, its least important
                    un-pinned camera is moved off instead. To bring cameras back without bumping others, raise the camera
                    limit or add GPU capacity.
                  </p>
                ) : null}
              </TabsContent>

              {/* Cameras on this GPU */}
              <TabsContent value="cameras">
                <Card>
                  <CardContent className="p-0">
                    {data.cameras.length === 0 ? (
                      <div className="px-4 py-10 text-center text-sm text-muted-foreground">
                        <Video className="mx-auto mb-2 h-8 w-8 opacity-40" />
                        No cameras assigned. Assign them on{" "}
                        <Link className="underline" to={`${ROUTES.OPS_CAMERA_DISTRIBUTION}?server=${serverId}`}>
                          Camera Distribution
                        </Link>
                        .
                      </div>
                    ) : (
                      <div className="overflow-x-auto">
                        <Table className="min-w-[860px] table-fixed">
                          <colgroup>
                            <col className="w-[26%]" />
                            <col className="w-[26%]" />
                            <col className="w-[12%]" />
                            <col className="w-[20%]" />
                            <col className="w-[16%]" />
                          </colgroup>
                          <TableHeader>
                            <TableRow>
                              <TableHead>Camera</TableHead>
                              <TableHead>AI models</TableHead>
                              <TableHead>Status</TableHead>
                              <TableHead>On this GPU since</TableHead>
                              <TableHead className="text-right">Protection</TableHead>
                            </TableRow>
                          </TableHeader>
                          <TableBody>
                            {data.cameras.map((cam) => (
                              <TableRow key={cam.id}>
                                <TableCell className={WRAP}>
                                  <CameraCell cam={cam} />
                                </TableCell>
                                <TableCell className={cn(WRAP, "text-xs leading-snug text-muted-foreground")}>
                                  {cam.purposes.join(", ")}
                                </TableCell>
                                <TableCell className="align-top">
                                  <Badge variant={cam.status === "Online" ? "default" : "outline"}>{cam.status}</Badge>
                                </TableCell>
                                <TableCell className={cn(WRAP, "text-xs")}>
                                  {cam.on_server_since ? <Time iso={cam.on_server_since} /> : <span className="text-muted-foreground">Before history</span>}
                                </TableCell>
                                <TableCell className="text-right align-top">
                                  <Button
                                    size="sm"
                                    variant={cam.gpu_pinned ? "secondary" : "ghost"}
                                    disabled={pinningId === cam.id}
                                    onClick={() => void togglePin(cam)}
                                    title={
                                      cam.gpu_pinned
                                        ? `Pinned${cam.gpu_pinned_by ? ` by ${cam.gpu_pinned_by}` : ""}${cam.gpu_pinned_at ? ` on ${when(cam.gpu_pinned_at)}` : ""}. Click to unpin.`
                                        : "Pin as important: never removed when the GPU is overloaded"
                                    }
                                  >
                                    {cam.gpu_pinned ? (
                                      <>
                                        <Pin className="mr-1 h-4 w-4 fill-current text-amber-600" /> Pinned
                                      </>
                                    ) : (
                                      <>
                                        <PinOff className="mr-1 h-4 w-4 text-muted-foreground" /> Pin
                                      </>
                                    )}
                                  </Button>
                                </TableCell>
                              </TableRow>
                            ))}
                          </TableBody>
                        </Table>
                      </div>
                    )}
                  </CardContent>
                </Card>
              </TabsContent>

              {/* History */}
              <TabsContent value="history">
                <Card>
                  <CardHeader className="space-y-3 pb-3">
                    <div className="flex flex-wrap items-center gap-2">
                      <div className="relative min-w-[200px] flex-1">
                        <Search className="absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground" />
                        <Input
                          className="pl-8"
                          placeholder="Search camera or reason…"
                          value={historyQuery}
                          onChange={(e) => setHistoryQuery(e.target.value)}
                        />
                      </div>
                      <Select value={historyAction} onValueChange={setHistoryAction}>
                        <SelectTrigger className="w-[170px]">
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="all">All events</SelectItem>
                          <SelectItem value="removals">Removals</SelectItem>
                          <SelectItem value="restored">Restores</SelectItem>
                          <SelectItem value="assigned,moved,unassigned">Assign / move</SelectItem>
                          <SelectItem value="pinned,unpinned">Pin / unpin</SelectItem>
                        </SelectContent>
                      </Select>
                      <Select value={historyTrigger} onValueChange={setHistoryTrigger}>
                        <SelectTrigger className="w-[170px]">
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="all">Anyone</SelectItem>
                          <SelectItem value="guard">GPU guard</SelectItem>
                          <SelectItem value="admin">Admins</SelectItem>
                          <SelectItem value="auto_distribute">Auto-distribute</SelectItem>
                        </SelectContent>
                      </Select>
                      <Select value={historyDays} onValueChange={setHistoryDays}>
                        <SelectTrigger className="w-[140px]">
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="1">Last 24 h</SelectItem>
                          <SelectItem value="7">Last 7 days</SelectItem>
                          <SelectItem value="30">Last 30 days</SelectItem>
                          <SelectItem value="all">All time</SelectItem>
                        </SelectContent>
                      </Select>
                    </div>
                  </CardHeader>
                  <CardContent className="p-0">
                    {historyLoading && history.length === 0 ? (
                      <div className="flex items-center gap-2 px-4 py-10 text-sm text-muted-foreground">
                        <Loader2 className="h-4 w-4 animate-spin" /> Loading history…
                      </div>
                    ) : history.length === 0 ? (
                      <div className="px-4 py-10 text-center text-sm text-muted-foreground">No events match these filters.</div>
                    ) : (
                      <div className={cn("overflow-x-auto", historyLoading && "opacity-60")}>
                        <Table className="min-w-[1040px] table-fixed">
                          <colgroup>
                            <col className="w-[13%]" />
                            <col className="w-[14%]" />
                            <col className="w-[11%]" />
                            <col className="w-[20%]" />
                            <col className="w-[30%]" />
                            <col className="w-[12%]" />
                          </colgroup>
                          <TableHeader>
                            <TableRow>
                              <TableHead>When</TableHead>
                              <TableHead>Camera</TableHead>
                              <TableHead>What happened</TableHead>
                              <TableHead>Server · GPU</TableHead>
                              <TableHead>Why</TableHead>
                              <TableHead>By</TableHead>
                            </TableRow>
                          </TableHeader>
                          <TableBody>
                            {history.map((e) => {
                              const awayFromHere = e.action === "moved" && e.other_server_id === serverId
                              return (
                                <TableRow key={e.id}>
                                  <TableCell className={cn(WRAP, "text-xs")}>
                                    <Time iso={e.created_at} />
                                  </TableCell>
                                  <TableCell className={WRAP}>
                                    <p className="text-sm font-medium leading-snug">{e.camera_label}</p>
                                    <p className="font-mono text-[11px] text-muted-foreground">{e.camera_code}</p>
                                  </TableCell>
                                  <TableCell className={WRAP}>
                                    <ActionBadge action={e.action} />
                                    {awayFromHere ? <p className="mt-1 text-[11px] text-muted-foreground">left this server</p> : null}
                                  </TableCell>
                                  <TableCell className={cn(WRAP, "text-xs")}>
                                    {e.server_id && e.server_id !== serverId ? (
                                      <Link className="font-medium underline-offset-2 hover:underline" to={getOpsMlServerDetailPath(e.server_id)}>
                                        {e.server_name}
                                      </Link>
                                    ) : (
                                      <p className="font-medium">{e.server_name || "—"}</p>
                                    )}
                                    <p className="leading-snug text-muted-foreground" title={e.gpu_label}>
                                      {e.gpu_label || "—"}
                                    </p>
                                    {e.other_server_name ? (
                                      <p className="text-muted-foreground">
                                        {e.action === "moved" ? "from " : "was on "}
                                        {e.other_server_name}
                                      </p>
                                    ) : null}
                                    {e.cameras_on_server != null ? (
                                      <p className="text-muted-foreground">{e.cameras_on_server} cameras after</p>
                                    ) : null}
                                  </TableCell>
                                  <TableCell className={cn(WRAP, "text-xs")}>
                                    <TriggerTag trigger={e.trigger} label={e.trigger_label} />
                                    {e.reason ? <p className="mt-1 leading-snug text-muted-foreground">{e.reason}</p> : null}
                                    {metricsText(e.metrics) ? (
                                      <p className="mt-0.5 leading-snug text-muted-foreground">{metricsText(e.metrics)}</p>
                                    ) : null}
                                  </TableCell>
                                  <TableCell className={cn(WRAP, "text-xs")}>{e.actor_name || "—"}</TableCell>
                                </TableRow>
                              )
                            })}
                          </TableBody>
                        </Table>
                      </div>
                    )}
                    <div className="flex items-center justify-between gap-2 border-t px-4 py-2.5 text-xs text-muted-foreground">
                      <span>
                        {historyCount} event{historyCount === 1 ? "" : "s"}
                      </span>
                      <div className="flex items-center gap-2">
                        <Button size="sm" variant="outline" disabled={historyPage <= 1 || historyLoading} onClick={() => setHistoryPage((p) => p - 1)}>
                          Previous
                        </Button>
                        <span className="tabular-nums">
                          Page {historyPage} of {totalPages}
                        </span>
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={historyPage >= totalPages || historyLoading}
                          onClick={() => setHistoryPage((p) => p + 1)}
                        >
                          Next
                        </Button>
                      </div>
                    </div>
                  </CardContent>
                </Card>
              </TabsContent>
            </Tabs>

            {load && !load.reachable ? (
              <div className="flex items-start gap-2 rounded-md border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-700">
                <ServerCrash className="mt-0.5 h-4 w-4 shrink-0" />
                <span>
                  The ML service is not answering{s?.last_error ? `: ${s.last_error}` : "."} Camera lists and history above
                  come from the database and stay accurate.
                </span>
              </div>
            ) : null}
          </>
        )}
      </div>
    </ModulePageLayout>
  )
}
