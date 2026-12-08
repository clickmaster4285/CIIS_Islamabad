"use client"

import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Link, Navigate, useNavigate } from "react-router-dom"
import {
  Activity,
  Cable,
  ChevronRight,
  Cpu,
  Flame,
  LayoutGrid,
  Loader2,
  Plus,
  RefreshCw,
  Server,
  Trash2,
  Video,
  Wifi,
  WifiOff,
} from "lucide-react"
import { ModulePageLayout } from "@/components/dashboard/module-page-layout"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { getStoredUser } from "@/lib/auth"
import { fetchSites, type SiteRecord } from "@/lib/cameras-api"
import { ServerLoadPanel, type LoadSample } from "@/components/operations/ServerLoadPanel"
import { OpsStreamTile } from "@/components/operations/OpsStreamTile"
import {
  createRemoteServer,
  deleteRemoteServer,
  fetchServerCameras,
  fetchServerLoads,
  listRemoteServers,
  probeMlGpus,
  removeServerCamera,
  testRemoteServer,
  updateRemoteServer,
  type MlGpuInfo,
  type OpsCamera,
  type RemoteServerRecord,
  type ServerLoadSnapshot,
} from "@/lib/ops-central-api"
import { normalizeRole } from "@/lib/role-access"
import { ROUTES, getOpsMlServerDetailPath } from "@/routes/config"
import { cn } from "@/lib/utils"

function healthTone(health: string): "ok" | "bad" | "unknown" {
  const h = (health || "").toLowerCase()
  if (h === "ok" || h === "healthy" || h === "up" || h === "online") return "ok"
  if (h === "error" || h === "down" || h === "unreachable" || h === "offline") return "bad"
  return "unknown"
}

/** 5 s polling × 60 samples = the last 5 minutes on the trend charts. */
const LOAD_POLL_MS = 5000
const LOAD_HISTORY = 60

function formatGpuOption(gpu: MlGpuInfo): string {
  const mem = gpu.total_memory_mb ? ` · ${gpu.total_memory_mb} MB` : ""
  return `GPU ${gpu.index} · ${gpu.name}${mem}`
}

function labelForGpu(gpu: MlGpuInfo): string {
  return formatGpuOption(gpu)
}

/** Cameras an ML node reports as registered (its /live/status), from the last fetch. */
type FetchedCameras = { cameras: OpsCamera[]; error?: string; at: number }

function isCameraLive(cam: OpsCamera): boolean {
  return Boolean(cam.connected || cam.has_frame)
}

export default function OpsMlServersPage() {
  const navigate = useNavigate()
  const user = getStoredUser()
  const isOpsAdmin = normalizeRole(user?.role) === "IT_SUPERADMIN"

  const [servers, setServers] = useState<RemoteServerRecord[]>([])
  const [sites, setSites] = useState<SiteRecord[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [statusMsg, setStatusMsg] = useState<string | null>(null)
  const [showAdd, setShowAdd] = useState(false)
  const [saving, setSaving] = useState(false)
  const [testingId, setTestingId] = useState<number | null>(null)
  const [editingId, setEditingId] = useState<number | null>(null)

  const [formName, setFormName] = useState("")
  const [formMl, setFormMl] = useState("")
  const [formGpu, setFormGpu] = useState("")
  const [formGpuDevice, setFormGpuDevice] = useState<string>("")
  const [formMax, setFormMax] = useState("25")
  const [formSite, setFormSite] = useState<string>("")
  const [detectedGpus, setDetectedGpus] = useState<MlGpuInfo[]>([])
  const [detectingGpus, setDetectingGpus] = useState(false)
  const [serverGpus, setServerGpus] = useState<Record<number, MlGpuInfo[]>>({})

  /** Ignore stale probe responses (URL auto-probe vs Detect click). */
  const probeSeq = useRef(0)
  const formGpuDeviceRef = useRef(formGpuDevice)
  const formGpuRef = useRef(formGpu)
  formGpuDeviceRef.current = formGpuDevice
  formGpuRef.current = formGpu

  const applyGpuList = useCallback(
    (
      gpus: MlGpuInfo[],
      opts?: { mlDevice?: string | number | null; forceSelect?: boolean }
    ) => {
      setDetectedGpus(gpus)
      if (!gpus.length) return
      const currentDevice = formGpuDeviceRef.current
      const currentLabel = formGpuRef.current
      const preferred =
        (!opts?.forceSelect && currentDevice !== ""
          ? gpus.find((g) => String(g.index) === currentDevice)
          : null) ||
        (opts?.mlDevice != null && String(opts.mlDevice) !== "cpu"
          ? gpus.find((g) => String(g.index) === String(opts.mlDevice))
          : null) ||
        gpus[0]
      if (!preferred) return
      if (opts?.forceSelect || currentDevice === "" || !currentLabel.trim()) {
        setFormGpuDevice(String(preferred.index))
        setFormGpu(labelForGpu(preferred))
      } else {
        const match = gpus.find((g) => String(g.index) === currentDevice)
        if (match) setFormGpu(labelForGpu(match))
      }
    },
    []
  )

  const detectGpusForUrl = useCallback(
    async (url: string, opts?: { silent?: boolean; forceSelect?: boolean }) => {
      const trimmed = url.trim()
      const seq = ++probeSeq.current
      if (!opts?.silent) {
        setDetectingGpus(true)
        setError(null)
        setStatusMsg(null)
      }
      try {
        // Empty URL → GPUs on this Django host; otherwise probe that ML node.
        const result = await probeMlGpus(trimmed || undefined)
        if (seq !== probeSeq.current) return result.gpus || []
        const gpus = result.gpus || []
        if (gpus.length > 0) {
          applyGpuList(gpus, {
            mlDevice: result.ml_device,
            forceSelect: opts?.forceSelect === true,
          })
          if (!opts?.silent) {
            const where = result.ml_base_url || "this host"
            setStatusMsg(
              `Detected ${gpus.length} GPU${gpus.length === 1 ? "" : "s"} on ${where}`
            )
          }
        } else if (!opts?.silent) {
          setDetectedGpus([])
          setError(
            result.error ||
              "No GPUs found. Install NVIDIA drivers / nvidia-smi, or check the ML URL."
          )
        }
        return gpus
      } catch (e) {
        if (seq !== probeSeq.current) return []
        if (!opts?.silent) {
          setDetectedGpus([])
          setError(e instanceof Error ? e.message : "GPU detection failed")
        }
        return []
      } finally {
        if (!opts?.silent && seq === probeSeq.current) {
          setDetectingGpus(false)
        }
      }
    },
    [applyGpuList]
  )

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [list, siteRows] = await Promise.all([listRemoteServers(), fetchSites().catch(() => [])])
      setServers(list)
      setSites(siteRows.filter((s) => s.is_active))

      // Live GPU inventory for every active ML node (fills cards + assignment dropdown).
      const gpuEntries = await Promise.all(
        list
          .filter((s) => s.is_active && (s.resolved_ml_base_url || s.ml_base_url))
          .map(async (s) => {
            const url = s.resolved_ml_base_url || s.ml_base_url || ""
            try {
              const result = await probeMlGpus(url)
              return [s.id, result.gpus || []] as const
            } catch {
              return [s.id, []] as const
            }
          })
      )
      const gpuMap: Record<number, MlGpuInfo[]> = {}
      for (const [id, gpus] of gpuEntries) {
        if (gpus.length) gpuMap[id] = gpus
      }
      setServerGpus(gpuMap)

      // Refresh stale/empty health so online nodes are not stuck showing offline.
      const needsProbe = list.filter((s) => {
        if (!s.is_active) return false
        const h = (s.last_health || "").toLowerCase()
        return !["online", "ok", "healthy", "up"].includes(h) || !s.gpu
      })
      if (needsProbe.length > 0) {
        const refreshed = await Promise.all(
          needsProbe.map(async (s) => {
            try {
              const result = await testRemoteServer(s.id)
              return result.server ?? null
            } catch {
              return null
            }
          })
        )
        const byId = new Map(
          refreshed.filter((s): s is RemoteServerRecord => Boolean(s)).map((s) => [s.id, s])
        )
        if (byId.size > 0) {
          setServers((prev) => prev.map((s) => byId.get(s.id) ?? s))
        }
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load ML servers")
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    if (isOpsAdmin) void load()
  }, [isOpsAdmin, load])

  // ——— Cameras connected to each ML server (what that node is actually running) ———
  const [fetched, setFetched] = useState<Record<number, FetchedCameras>>({})
  const [fetchingIds, setFetchingIds] = useState<number[]>([])
  const [liveServerId, setLiveServerId] = useState<number | null>(null)
  const [removingCameraKey, setRemovingCameraKey] = useState<string | null>(null)
  const autoFetched = useRef(false)

  const fetchCamerasFor = useCallback(async (id: number): Promise<FetchedCameras> => {
    setFetchingIds((prev) => (prev.includes(id) ? prev : [...prev, id]))
    let entry: FetchedCameras
    try {
      const result = await fetchServerCameras(id)
      entry = { cameras: result.cameras, at: Date.now() }
    } catch (e) {
      entry = { cameras: [], error: e instanceof Error ? e.message : "Not answering", at: Date.now() }
    }
    setFetched((prev) => ({ ...prev, [id]: entry }))
    setFetchingIds((prev) => prev.filter((x) => x !== id))
    return entry
  }, [])

  const fetchAllCameras = useCallback(
    async (list: RemoteServerRecord[], opts?: { quiet?: boolean }) => {
      const active = list.filter((s) => s.is_active)
      if (!active.length) return
      if (!opts?.quiet) {
        setError(null)
        setStatusMsg(null)
      }
      const results = await Promise.all(active.map((s) => fetchCamerasFor(s.id)))
      if (opts?.quiet) return
      const total = results.reduce((n, r) => n + r.cameras.length, 0)
      const live = results.reduce((n, r) => n + r.cameras.filter(isCameraLive).length, 0)
      const failed = results.filter((r) => r.error).length
      setStatusMsg(
        `Fetched ${total} camera${total === 1 ? "" : "s"} from ${active.length - failed} ML server` +
          `${active.length - failed === 1 ? "" : "s"} (${live} sending video)` +
          (failed ? ` · ${failed} server${failed === 1 ? "" : "s"} not answering` : "")
      )
    },
    [fetchCamerasFor]
  )

  // First visit: show what every server is running without a click.
  useEffect(() => {
    if (autoFetched.current || loading || servers.length === 0) return
    autoFetched.current = true
    void fetchAllCameras(servers, { quiet: true })
  }, [loading, servers, fetchAllCameras])

  // Cameras added / removed elsewhere in the app: refresh the lists already shown.
  useEffect(() => {
    if (!isOpsAdmin) return
    const onCameraUpdated = () => {
      for (const id of Object.keys(fetched)) void fetchCamerasFor(Number(id))
    }
    window.addEventListener("camera-integration-updated", onCameraUpdated)
    return () => window.removeEventListener("camera-integration-updated", onCameraUpdated)
  }, [isOpsAdmin, fetched, fetchCamerasFor])

  const onRemoveCamera = async (serverId: number, cam: OpsCamera) => {
    const label = cam.name || cam.code || "this camera"
    if (!window.confirm(`Remove ${label} from this ML server? Its detections stop on this server.`)) return
    const key = `${serverId}:${cam.ml_stream_key || cam.code || cam.id}`
    setRemovingCameraKey(key)
    setError(null)
    try {
      const result = await removeServerCamera(serverId, {
        stream_key: cam.ml_stream_key || cam.code,
        camera_id: cam.id,
        code: cam.code,
      })
      const warn = result.warnings.length ? ` (${result.warnings[0]})` : ""
      setStatusMsg(`Removed ${label}${warn}`)
      await fetchCamerasFor(serverId)
    } catch (e) {
      setError(e instanceof Error ? e.message : "Remove camera failed")
    } finally {
      setRemovingCameraKey(null)
    }
  }

  const fetchedTotals = useMemo(() => {
    const rows = Object.values(fetched)
    return {
      servers: rows.length,
      cameras: rows.reduce((n, r) => n + r.cameras.length, 0),
      live: rows.reduce((n, r) => n + r.cameras.filter(isCameraLive).length, 0),
    }
  }, [fetched])

  // ——— Live GPU / CPU load (polled while the tab is visible) ———
  const [loadSnap, setLoadSnap] = useState<ServerLoadSnapshot | null>(null)
  const [loadHistory, setLoadHistory] = useState<Record<number, LoadSample[]>>({})
  const [loadError, setLoadError] = useState<string | null>(null)

  useEffect(() => {
    if (!isOpsAdmin) return
    let cancelled = false
    let busy = false
    const tick = async () => {
      if (busy || document.visibilityState === "hidden") return
      busy = true
      try {
        const snap = await fetchServerLoads()
        if (cancelled) return
        setLoadSnap(snap)
        setLoadError(null)
        const t = Date.now()
        setLoadHistory((prev) => {
          const next: Record<number, LoadSample[]> = {}
          for (const row of snap.servers) {
            const sample: LoadSample = {
              t,
              gpu: row.reachable ? row.gpu?.util_pct ?? null : null,
              cpu: row.reachable ? row.cpu?.cpu_pct ?? null : null,
            }
            next[row.server_id] = [...(prev[row.server_id] || []), sample].slice(-LOAD_HISTORY)
          }
          return next
        })
      } catch (e) {
        if (!cancelled) setLoadError(e instanceof Error ? e.message : "Could not read server load")
      } finally {
        busy = false
      }
    }
    void tick()
    const id = window.setInterval(() => void tick(), LOAD_POLL_MS)
    const onVisible = () => {
      if (document.visibilityState === "visible") void tick()
    }
    document.addEventListener("visibilitychange", onVisible)
    return () => {
      cancelled = true
      window.clearInterval(id)
      document.removeEventListener("visibilitychange", onVisible)
    }
  }, [isOpsAdmin])

  const fleet = useMemo(() => {
    const rows = loadSnap?.servers || []
    return {
      active: servers.filter((s) => s.is_active).length,
      answering: rows.filter((r) => r.reachable).length,
      assigned: rows.reduce((n, r) => n + (r.assigned_count || 0), 0),
      capacity: rows.reduce((n, r) => n + (r.max_cameras || 0), 0),
      offloaded: rows.reduce((n, r) => n + (r.offloaded_count || 0), 0),
      overloaded: rows.filter((r) => r.status === "overloaded").length,
      busy: rows.filter((r) => r.status === "busy").length,
    }
  }, [loadSnap, servers])

  // Soft auto-fill when URL changes — never spins Detect button; stale replies ignored.
  useEffect(() => {
    if (!showAdd) return
    const url = formMl.trim()
    if (!url || url.length < 7) return
    const t = window.setTimeout(() => {
      void detectGpusForUrl(url, { silent: true, forceSelect: false })
    }, 700)
    return () => window.clearTimeout(t)
  }, [formMl, showAdd, detectGpusForUrl])

  const resetForm = () => {
    probeSeq.current += 1
    setFormName("")
    setFormMl("")
    setFormGpu("")
    setFormGpuDevice("")
    setFormMax("25")
    setFormSite("")
    setDetectedGpus([])
    setDetectingGpus(false)
    setEditingId(null)
    setShowAdd(false)
  }

  const selectGpu = (gpu: MlGpuInfo | null) => {
    if (!gpu) {
      setFormGpuDevice("")
      setFormGpu("")
      return
    }
    setFormGpuDevice(String(gpu.index))
    setFormGpu(labelForGpu(gpu))
  }

  const onDetectGpus = async () => {
    // Invalidate in-flight silent probes so they cannot wipe this click result.
    probeSeq.current += 1
    await detectGpusForUrl(formMl.trim(), { silent: false, forceSelect: true })
  }

  const onSave = async () => {
    if (!formName.trim() || !formMl.trim()) {
      setError("Server name and ML URL / IP are required.")
      return
    }
    const maxCameras = Math.max(1, Number.parseInt(formMax, 10) || 25)
    const gpuDevice =
      formGpuDevice !== "" && Number.isFinite(Number(formGpuDevice))
        ? Number(formGpuDevice)
        : null
    setSaving(true)
    setError(null)
    try {
      const payload = {
        name: formName.trim(),
        connection_mode: "ml" as const,
        ml_base_url: formMl.trim(),
        gpu: formGpu.trim(),
        gpu_device: gpuDevice,
        max_cameras: maxCameras,
        site: formSite ? Number(formSite) : null,
        is_active: true,
      }
      if (editingId) {
        await updateRemoteServer(editingId, payload)
        setStatusMsg(`Updated ${payload.name}`)
      } else {
        await createRemoteServer(payload)
        setStatusMsg(`Saved ${payload.name}`)
      }
      resetForm()
      await load()
    } catch (e) {
      setError(e instanceof Error ? e.message : "Save failed")
    } finally {
      setSaving(false)
    }
  }

  const onEdit = (server: RemoteServerRecord) => {
    setEditingId(server.id)
    setShowAdd(true)
    setFormName(server.name)
    setFormMl(server.ml_base_url || server.resolved_ml_base_url || "")
    setFormGpu(server.gpu || "")
    setFormGpuDevice(server.gpu_device != null ? String(server.gpu_device) : "")
    setFormMax(String(server.max_cameras ?? 25))
    setFormSite(server.site != null ? String(server.site) : "")
    const cached = serverGpus[server.id] || []
    setDetectedGpus(cached)
  }

  const onTest = async (id: number) => {
    setTestingId(id)
    setError(null)
    try {
      const gpuDevice =
        editingId === id && formGpuDevice !== "" && Number.isFinite(Number(formGpuDevice))
          ? Number(formGpuDevice)
          : undefined
      const result = await testRemoteServer(
        id,
        gpuDevice != null ? { gpu_device: gpuDevice } : undefined
      )
      if (result.gpus?.length) {
        applyGpuList(result.gpus, { forceSelect: editingId === id })
        setServerGpus((prev) => ({ ...prev, [id]: result.gpus || [] }))
      }
      if (result.server && editingId === id) {
        setFormGpu(result.server.gpu || formGpu)
        if (result.server.gpu_device != null) {
          setFormGpuDevice(String(result.server.gpu_device))
        }
      }
      setStatusMsg(result.ok ? "Connection healthy — GPU synced" : result.error || "Unreachable")
      await load()
    } catch (e) {
      setError(e instanceof Error ? e.message : "Test failed")
    } finally {
      setTestingId(null)
    }
  }

  const onDelete = async (server: RemoteServerRecord) => {
    if (!window.confirm(`Remove ML server “${server.name}”? Assigned cameras will become unassigned.`)) {
      return
    }
    try {
      await deleteRemoteServer(server.id)
      setStatusMsg(`Removed ${server.name}`)
      await load()
    } catch (e) {
      setError(e instanceof Error ? e.message : "Delete failed")
    }
  }

  if (!isOpsAdmin) {
    return <Navigate to={ROUTES.DASHBOARD} replace />
  }

  return (
    <ModulePageLayout
      title="ML Servers"
      description="Live GPU and CPU load of every ML node, cameras removed for load, and node setup. Open a server for its full camera history."
      breadcrumbs={[{ label: "ML Servers" }]}
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => navigate(ROUTES.OPS_CAMERA_DISTRIBUTION)}>
            <LayoutGrid className="mr-1.5 h-4 w-4" />
            Distribution
          </Button>
          <Button variant="outline" size="sm" onClick={() => void load()} disabled={loading}>
            <RefreshCw className={cn("mr-1.5 h-4 w-4", loading && "animate-spin")} />
            Refresh
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => void fetchAllCameras(servers)}
            disabled={fetchingIds.length > 0 || servers.length === 0}
          >
            {fetchingIds.length > 0 ? (
              <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />
            ) : (
              <Video className="mr-1.5 h-4 w-4" />
            )}
            Fetch all cameras
          </Button>
          <Button
            size="sm"
            onClick={() => {
              if (showAdd) resetForm()
              else setShowAdd(true)
            }}
          >
            <Plus className="mr-1.5 h-4 w-4" />
            {showAdd ? "Cancel" : "Add ML Server"}
          </Button>
        </div>
      }
    >
      <div className="space-y-6">
        {error ? (
          <div className="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-800">
            {error}
          </div>
        ) : null}
        {statusMsg ? (
          <div className="rounded-md border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
            {statusMsg}
          </div>
        ) : null}

        {showAdd ? (
          <Card>
            <CardHeader>
              <CardTitle className="text-base">
                {editingId ? "Edit ML Server" : "Add ML Server"}
              </CardTitle>
            </CardHeader>
            <CardContent className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <Label>Server Name</Label>
                <Input
                  value={formName}
                  onChange={(e) => setFormName(e.target.value)}
                  placeholder="DIK-ML-01"
                />
              </div>
              <div className="space-y-2">
                <Label>IP / ML API URL</Label>
                <Input
                  value={formMl}
                  onChange={(e) => setFormMl(e.target.value)}
                  placeholder="192.168.1.101:8100"
                />
                <p className="text-xs text-muted-foreground">Port 8100 added if omitted.</p>
              </div>
              <div className="space-y-2">
                <Label>Site</Label>
                <Select value={formSite || "__none__"} onValueChange={(v) => setFormSite(v === "__none__" ? "" : v)}>
                  <SelectTrigger>
                    <SelectValue placeholder="Optional site" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="__none__">No site</SelectItem>
                    {sites.map((s) => (
                      <SelectItem key={s.id} value={String(s.id)}>
                        {s.name} ({s.code})
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-2 sm:col-span-2">
                <div className="flex flex-wrap items-end justify-between gap-2">
                  <div className="space-y-1">
                    <Label>GPU assignment</Label>
                    <p className="text-xs text-muted-foreground">
                      Click Detect GPUs to load devices from this PC (nvidia-smi) or from the ML
                      URL if set, then click a GPU to assign it.
                    </p>
                  </div>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => void onDetectGpus()}
                    disabled={detectingGpus}
                  >
                    {detectingGpus ? (
                      <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                    )}
                    Detect GPUs
                  </Button>
                </div>

                {detectingGpus ? (
                  <p className="flex items-center gap-2 text-xs text-muted-foreground">
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    Fetching GPUs from ML host…
                  </p>
                ) : null}

                {detectedGpus.length > 0 ? (
                  <div className="space-y-2">
                    <div className="flex flex-wrap gap-2">
                      {detectedGpus.map((g) => {
                        const selected = formGpuDevice === String(g.index)
                        return (
                          <button
                            key={g.index}
                            type="button"
                            onClick={() => selectGpu(g)}
                            className={cn(
                              "rounded-md border px-3 py-2 text-left text-xs transition-colors",
                              selected
                                ? "border-sky-500 bg-sky-50 text-sky-900 ring-1 ring-sky-300"
                                : "border-border bg-background hover:bg-muted/60"
                            )}
                          >
                            <span className="font-medium">{formatGpuOption(g)}</span>
                            {g.free_memory_mb != null ? (
                              <span className="mt-0.5 block text-[10px] text-muted-foreground">
                                {g.free_memory_mb} MB free
                              </span>
                            ) : null}
                          </button>
                        )
                      })}
                    </div>
                    {formGpu ? (
                      <p className="text-xs text-muted-foreground">Assigned: {formGpu}</p>
                    ) : null}
                  </div>
                ) : (
                  <Input
                    value={formGpu}
                    onChange={(e) => setFormGpu(e.target.value)}
                    placeholder="Click Detect GPUs, or type a label (e.g. GPU 0 · RTX A6000)"
                  />
                )}
                {formGpuDevice !== "" ? (
                  <p className="text-xs text-amber-700/90">
                    This ML process must run with{" "}
                    <code className="rounded bg-muted px-1">ML_DEVICE={formGpuDevice}</code>
                    {" "}(or matching{" "}
                    <code className="rounded bg-muted px-1">CUDA_VISIBLE_DEVICES</code>
                    ). For two GPUs, run two ML instances on different ports and register each here.
                  </p>
                ) : null}
              </div>
              <div className="space-y-2">
                <Label>Maximum Cameras</Label>
                <Input
                  type="number"
                  min={1}
                  value={formMax}
                  onChange={(e) => setFormMax(e.target.value)}
                  placeholder="25"
                />
              </div>
              <div className="flex items-end gap-2 sm:col-span-2">
                <Button onClick={() => void onSave()} disabled={saving}>
                  {saving ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Server className="mr-2 h-4 w-4" />}
                  Save
                </Button>
                {editingId ? (
                  <Button
                    variant="outline"
                    onClick={() => void onTest(editingId)}
                    disabled={testingId === editingId}
                  >
                    {testingId === editingId ? (
                      <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                    ) : (
                      <Cable className="mr-2 h-4 w-4" />
                    )}
                    Test Connection
                  </Button>
                ) : null}
              </div>
            </CardContent>
          </Card>
        ) : null}

        {loadError ? (
          <p className="text-xs text-amber-700">Live load: {loadError}</p>
        ) : null}

        {servers.length > 0 ? (
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
            {[
              {
                label: "ML servers answering",
                value: `${fleet.answering} / ${fleet.active}`,
                sub: fleet.active - fleet.answering ? `${fleet.active - fleet.answering} not answering` : "All answering",
                tone: fleet.active - fleet.answering ? "bad" : undefined,
              },
              {
                label: "Cameras on GPUs",
                value: fleet.capacity ? `${fleet.assigned} / ${fleet.capacity}` : String(fleet.assigned),
                sub: fleet.capacity ? `${Math.max(0, fleet.capacity - fleet.assigned)} free slots` : "No limits set",
              },
              {
                label: "Removed from GPUs",
                value: String(fleet.offloaded),
                sub: fleet.offloaded ? "Detections stopped: see server details" : "All cameras running",
                tone: fleet.offloaded ? "bad" : undefined,
              },
              {
                label: "Servers overloaded",
                value: String(fleet.overloaded),
                sub: fleet.busy ? `${fleet.busy} more running high` : "None running high",
                tone: fleet.overloaded ? "bad" : fleet.busy ? "warn" : undefined,
              },
            ].map((t) => (
              <div key={t.label} className="rounded-xl border bg-card px-4 py-3 shadow-sm">
                <p className="text-xs text-muted-foreground">{t.label}</p>
                <p
                  className={cn(
                    "mt-1 text-2xl font-semibold tabular-nums leading-none",
                    t.tone === "bad" && "text-red-700",
                    t.tone === "warn" && "text-amber-700"
                  )}
                >
                  {t.value}
                </p>
                <p className="mt-1 text-[11px] text-muted-foreground">{t.sub}</p>
              </div>
            ))}
          </div>
        ) : null}

        {loading && servers.length === 0 ? (
          <div className="flex items-center gap-2 text-sm text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" /> Loading ML servers…
          </div>
        ) : servers.length === 0 ? (
          <Card>
            <CardContent className="py-10 text-center text-sm text-muted-foreground">
              No ML servers yet. Add DIK-ML-01 / 02 / 03 with max 25 cameras each.
            </CardContent>
          </Card>
        ) : (
          <div className="grid gap-4 md:grid-cols-2 2xl:grid-cols-3">
            {servers.map((server) => {
              const tone = healthTone(server.last_health)
              const live = loadSnap?.servers.find((r) => r.server_id === server.id)
              const assigned = live?.assigned_count ?? server.assigned_count ?? 0
              const max = live?.max_cameras ?? server.max_cameras ?? 0
              const usedPct = max ? Math.min(100, Math.round((assigned / max) * 100)) : 0
              const offloaded = live?.offloaded_count ?? 0
              const status: "ok" | "busy" | "overloaded" | "down" | "inactive" | "unknown" = !server.is_active
                ? "inactive"
                : live
                  ? live.status === "unreachable"
                    ? "down"
                    : live.status
                  : tone === "bad"
                    ? "down"
                    : "unknown"
              const badge = {
                ok: { cls: "border-emerald-300 bg-emerald-50 text-emerald-700", Icon: Wifi, label: "Healthy" },
                busy: { cls: "border-amber-300 bg-amber-50 text-amber-800", Icon: Activity, label: "Load high" },
                overloaded: { cls: "border-red-300 bg-red-50 text-red-700", Icon: Flame, label: "Overloaded" },
                down: { cls: "border-red-300 bg-red-50 text-red-700", Icon: WifiOff, label: "Not answering" },
                inactive: { cls: "border-slate-300 bg-slate-50 text-slate-600", Icon: WifiOff, label: "Disabled" },
                unknown: { cls: "border-slate-300 bg-slate-50 text-slate-600", Icon: Loader2, label: "Checking…" },
              }[status]
              const detailPath = getOpsMlServerDetailPath(server.id)
              return (
                <Card
                  key={server.id}
                  className={cn(
                    "flex flex-col overflow-hidden transition-shadow hover:shadow-md",
                    status === "overloaded" && "border-red-300",
                    status === "down" && "border-red-200"
                  )}
                >
                  <CardHeader className="space-y-2 pb-3">
                    <div className="flex items-start justify-between gap-2">
                      <div className="flex min-w-0 items-center gap-2.5">
                        <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border bg-muted/50">
                          <Server className="h-4 w-4 text-muted-foreground" aria-hidden />
                        </span>
                        <div className="min-w-0">
                          <CardTitle className="truncate text-base">
                            <Link to={detailPath} className="hover:underline">
                              {server.name}
                            </Link>
                          </CardTitle>
                          <p className="truncate font-mono text-[11px] text-muted-foreground">
                            {server.resolved_ml_base_url || server.ml_base_url || "—"}
                          </p>
                        </div>
                      </div>
                      <span
                        className={cn(
                          "inline-flex shrink-0 items-center gap-1 rounded-md border px-2 py-0.5 text-[11px] font-medium",
                          badge.cls
                        )}
                      >
                        <badge.Icon className={cn("h-3 w-3", status === "unknown" && "animate-spin")} aria-hidden />
                        {badge.label}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5 text-xs">
                      <Cpu className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden />
                      <span className="truncate font-medium" title={server.gpu || undefined}>
                        {server.gpu || (server.gpu_device != null ? `GPU ${server.gpu_device}` : "GPU not detected")}
                      </span>
                      <span className="ml-auto shrink-0 text-muted-foreground">
                        {server.site_name || server.site_code || "No site"}
                      </span>
                    </div>
                  </CardHeader>
                  <CardContent className="flex flex-1 flex-col gap-3 text-sm">
                    {/* capacity */}
                    <div>
                      <div className="mb-1 flex items-baseline justify-between text-xs">
                        <span className="text-muted-foreground">Cameras on GPU</span>
                        <span className="font-semibold tabular-nums">
                          {assigned}
                          {max ? <span className="font-normal text-muted-foreground"> / {max} limit</span> : " · no limit"}
                        </span>
                      </div>
                      {max ? (
                        <div
                          className={cn("h-2 overflow-hidden rounded-full", usedPct >= 100 ? "bg-amber-100" : "bg-sky-100")}
                          role="meter"
                          aria-label="Cameras on GPU"
                          aria-valuenow={assigned}
                          aria-valuemax={max}
                        >
                          <div
                            className={cn("h-full rounded-full", usedPct >= 100 ? "bg-amber-500" : "bg-sky-600")}
                            style={{ width: `${usedPct}%` }}
                          />
                        </div>
                      ) : null}
                    </div>

                    {fetched[server.id] ? (
                      <button
                        type="button"
                        onClick={() =>
                          document.getElementById(`ml-cams-${server.id}`)?.scrollIntoView({ behavior: "smooth" })
                        }
                        className={cn(
                          "flex items-center justify-between gap-2 rounded-md border px-3 py-2 text-left text-xs",
                          fetched[server.id].error
                            ? "border-red-200 bg-red-50 text-red-800"
                            : "border-border bg-muted/40 text-foreground hover:bg-muted/70"
                        )}
                      >
                        <span>
                          {fetched[server.id].error ? (
                            <>Camera list: {fetched[server.id].error}</>
                          ) : (
                            <>
                              <span className="font-semibold tabular-nums">{fetched[server.id].cameras.length}</span>{" "}
                              connected camera{fetched[server.id].cameras.length === 1 ? "" : "s"} ·{" "}
                              <span className="tabular-nums">
                                {fetched[server.id].cameras.filter(isCameraLive).length}
                              </span>{" "}
                              sending video
                            </>
                          )}
                        </span>
                        <ChevronRight className="h-4 w-4 shrink-0" aria-hidden />
                      </button>
                    ) : null}

                    {offloaded ? (
                      <Link
                        to={detailPath}
                        className="flex items-center justify-between gap-2 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-800 hover:bg-red-100"
                      >
                        <span>
                          <span className="font-semibold">{offloaded} camera{offloaded === 1 ? "" : "s"}</span> removed from
                          this GPU: detections stopped
                        </span>
                        <ChevronRight className="h-4 w-4 shrink-0" aria-hidden />
                      </Link>
                    ) : null}

                    {server.is_active ? (
                      <ServerLoadPanel
                        load={live}
                        limits={loadSnap?.limits}
                        history={loadHistory[server.id] || []}
                      />
                    ) : null}

                    {(serverGpus[server.id] || []).length > 1 ? (
                      <details className="text-[11px] text-muted-foreground">
                        <summary className="cursor-pointer select-none">
                          {(serverGpus[server.id] || []).length} GPUs on this host
                        </summary>
                        <ul className="mt-1 space-y-0.5">
                          {(serverGpus[server.id] || []).map((g) => (
                            <li key={g.index}>
                              {formatGpuOption(g)}
                              {server.gpu_device === g.index ? " ← this server" : ""}
                            </li>
                          ))}
                        </ul>
                      </details>
                    ) : null}

                    <div className="mt-auto flex flex-wrap items-center gap-2 border-t pt-3">
                      <Button size="sm" onClick={() => navigate(detailPath)}>
                        Details
                        <ChevronRight className="ml-1 h-4 w-4" />
                      </Button>
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => navigate(`${ROUTES.OPS_CAMERA_DISTRIBUTION}?server=${server.id}`)}
                      >
                        Cameras
                      </Button>
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => void fetchCamerasFor(server.id)}
                        disabled={!server.is_active || fetchingIds.includes(server.id)}
                        title="Fetch the cameras connected to this ML server"
                      >
                        {fetchingIds.includes(server.id) ? (
                          <Loader2 className="mr-1 h-4 w-4 animate-spin" />
                        ) : (
                          <Video className="mr-1 h-4 w-4" />
                        )}
                        Fetch cameras
                      </Button>
                      <Button size="sm" variant="outline" onClick={() => onEdit(server)}>
                        Manage
                      </Button>
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => void onTest(server.id)}
                        disabled={testingId === server.id}
                      >
                        {testingId === server.id ? <Loader2 className="h-4 w-4 animate-spin" /> : "Test"}
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        className="ml-auto text-red-600 hover:text-red-700"
                        onClick={() => void onDelete(server)}
                        aria-label={`Remove ${server.name}`}
                        title="Remove this ML server"
                      >
                        <Trash2 className="h-4 w-4" />
                      </Button>
                    </div>
                  </CardContent>
                </Card>
              )
            })}
          </div>
        )}

        {fetchedTotals.servers > 0 ? (
          <Card>
            <CardHeader className="pb-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle className="flex items-center gap-2 text-base">
                  <Video className="h-4 w-4" aria-hidden />
                  Connected cameras
                  <span className="text-sm font-normal text-muted-foreground">
                    {fetchedTotals.cameras} on {fetchedTotals.servers} server{fetchedTotals.servers === 1 ? "" : "s"} ·{" "}
                    {fetchedTotals.live} sending video
                  </span>
                </CardTitle>
                <p className="text-xs text-muted-foreground">
                  What each ML server is actually running. Open live view for one server at a time.
                </p>
              </div>
            </CardHeader>
            <CardContent className="space-y-4">
              {servers
                .filter((s) => fetched[s.id])
                .map((server) => {
                  const entry = fetched[server.id]
                  const isLive = liveServerId === server.id
                  const busy = fetchingIds.includes(server.id)
                  return (
                    <section
                      key={server.id}
                      id={`ml-cams-${server.id}`}
                      className="scroll-mt-20 rounded-lg border"
                      aria-label={`Cameras on ${server.name}`}
                    >
                      <div className="flex flex-wrap items-center gap-2 border-b bg-muted/30 px-3 py-2">
                        <Server className="h-4 w-4 text-muted-foreground" aria-hidden />
                        <span className="font-medium">{server.name}</span>
                        <span className="text-xs text-muted-foreground">
                          {entry.error
                            ? "not answering"
                            : `${entry.cameras.length} camera${entry.cameras.length === 1 ? "" : "s"} · ${
                                entry.cameras.filter(isCameraLive).length
                              } sending video · fetched ${new Date(entry.at).toLocaleTimeString()}`}
                        </span>
                        <div className="ml-auto flex items-center gap-2">
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() => void fetchCamerasFor(server.id)}
                            disabled={busy}
                            aria-label={`Fetch cameras for ${server.name} again`}
                          >
                            <RefreshCw className={cn("h-4 w-4", busy && "animate-spin")} />
                          </Button>
                          {entry.cameras.length > 0 ? (
                            <Button
                              size="sm"
                              variant={isLive ? "default" : "outline"}
                              onClick={() => setLiveServerId(isLive ? null : server.id)}
                            >
                              <Video className="mr-1 h-4 w-4" />
                              {isLive ? "Hide live view" : "Live view"}
                            </Button>
                          ) : null}
                        </div>
                      </div>
                      {entry.error ? (
                        <p className="px-3 py-3 text-sm text-red-700">{entry.error}</p>
                      ) : entry.cameras.length === 0 ? (
                        <p className="px-3 py-3 text-sm text-muted-foreground">No cameras running on this server.</p>
                      ) : isLive ? (
                        <div className="grid gap-3 p-3 sm:grid-cols-2 xl:grid-cols-3">
                          {entry.cameras.map((cam) => {
                            const key = `${server.id}:${cam.ml_stream_key || cam.code || cam.id}`
                            return (
                              <OpsStreamTile
                                key={key}
                                camera={cam}
                                onRemove={() => void onRemoveCamera(server.id, cam)}
                                removing={removingCameraKey === key}
                              />
                            )
                          })}
                        </div>
                      ) : (
                        <ul className="grid gap-x-4 gap-y-1 p-3 text-sm sm:grid-cols-2 xl:grid-cols-3">
                          {entry.cameras.map((cam) => {
                            const live = isCameraLive(cam)
                            return (
                              <li
                                key={`${server.id}:${cam.ml_stream_key || cam.code || cam.id}`}
                                className="flex min-w-0 items-center gap-2"
                              >
                                <span
                                  className={cn(
                                    "h-2 w-2 shrink-0 rounded-full",
                                    live ? "bg-emerald-500" : "bg-amber-500"
                                  )}
                                  aria-hidden
                                />
                                <span className="truncate">
                                  {cam.name || cam.code}
                                  <span className="text-muted-foreground">
                                    {" "}
                                    ·{" "}
                                    {[cam.nvr_name, cam.channel != null ? `Ch ${cam.channel}` : "", cam.code]
                                      .filter(Boolean)
                                      .join(" · ")}
                                  </span>
                                </span>
                                <span className="sr-only">{live ? "sending video" : "no video"}</span>
                              </li>
                            )
                          })}
                        </ul>
                      )}
                    </section>
                  )
                })}
            </CardContent>
          </Card>
        ) : null}
      </div>
    </ModulePageLayout>
  )
}
