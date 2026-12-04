"use client"

import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Navigate, useNavigate } from "react-router-dom"
import {
  Cable,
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
import { Badge } from "@/components/ui/badge"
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
import { normalizeRole } from "@/lib/role-access"
import { ROUTES } from "@/routes/config"
import {
  createRemoteServer,
  deleteRemoteServer,
  fetchServerCameras,
  listRemoteServers,
  quickConnect,
  removeServerCamera,
  testRemoteServer,
  withOpsStreamToken,
  type OpsCamera,
  type RemoteServerRecord,
} from "@/lib/ops-central-api"
import { cn } from "@/lib/utils"

/** Network address this app was opened on (e.g. 192.168.50.248) — default for new server URLs. */
const NETWORK_HOST =
  typeof window !== "undefined" && window.location.hostname ? window.location.hostname : "localhost"

function OpsStreamTile({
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
  const src = raw
    ? `${withOpsStreamToken(raw)}${withOpsStreamToken(raw).includes("?") ? "&" : "?"}r=${retry}`
    : null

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
              camera.status,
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
            {removing ? (
              <Loader2 className="h-4 w-4 animate-spin" />
            ) : (
              <Trash2 className="h-4 w-4" />
            )}
          </Button>
        ) : null}
      </div>
    </div>
  )
}

export default function OpsCentralPage() {
  const navigate = useNavigate()
  const user = getStoredUser()
  const isOpsAdmin = normalizeRole(user?.role) === "IT_SUPERADMIN"

  const [servers, setServers] = useState<RemoteServerRecord[]>([])
  const [selectedId, setSelectedId] = useState<string>("")
  const [cameras, setCameras] = useState<OpsCamera[]>([])
  const [loadingServers, setLoadingServers] = useState(true)
  const [loadingCameras, setLoadingCameras] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [statusMsg, setStatusMsg] = useState<string | null>(null)

  const [qcName, setQcName] = useState("Islamabad")
  const [qcMode, setQcMode] = useState<"django" | "ml">("django")
  const [qcDjango, setQcDjango] = useState(`${NETWORK_HOST}:8000`)
  const [qcMl, setQcMl] = useState(`${NETWORK_HOST}:8100`)
  const [qcLocation, setQcLocation] = useState("DI_KHAN")

  const [showAdd, setShowAdd] = useState(false)
  const [formName, setFormName] = useState("")
  const [formMode, setFormMode] = useState<"django" | "ml">("django")
  const [formDjango, setFormDjango] = useState("")
  const [formMl, setFormMl] = useState("")
  const [formLocation, setFormLocation] = useState("")
  const [saving, setSaving] = useState(false)
  const [removingCameraKey, setRemovingCameraKey] = useState<string | null>(null)
  /** Bumps when user deletes / cancels so in-flight connect timeouts cannot re-lock the UI. */
  const connectGen = useRef(0)

  const selectedServer = useMemo(
    () => servers.find((s) => String(s.id) === selectedId) || null,
    [servers, selectedId]
  )

  const cancelInFlightConnect = useCallback(() => {
    connectGen.current += 1
    setLoadingCameras(false)
  }, [])

  const loadServers = useCallback(async () => {
    setLoadingServers(true)
    setError(null)
    try {
      const list = await listRemoteServers()
      setServers(list)
      setSelectedId((prev) => {
        if (prev && list.some((s) => String(s.id) === prev)) return prev
        return list.length > 0 ? String(list[0].id) : ""
      })
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load servers")
    } finally {
      setLoadingServers(false)
    }
  }, [])

  useEffect(() => {
    if (isOpsAdmin) void loadServers()
  }, [isOpsAdmin, loadServers])

  const connectSaved = useCallback(
    async (id: number) => {
      const gen = ++connectGen.current
      setLoadingCameras(true)
      setError(null)
      setStatusMsg(null)
      try {
        await testRemoteServer(id)
        if (gen !== connectGen.current) return
        const result = await fetchServerCameras(id)
        if (gen !== connectGen.current) return
        setCameras(result.cameras)
        setStatusMsg(
          `Connected to ${result.server_name || "city server"} — ${result.count} camera(s) on this node only`
        )
        await loadServers()
      } catch (e) {
        if (gen !== connectGen.current) return
        setCameras([])
        setError(e instanceof Error ? e.message : "Connect failed")
      } finally {
        if (gen === connectGen.current) setLoadingCameras(false)
      }
    },
    [loadServers]
  )

  useEffect(() => {
    if (!isOpsAdmin || !selectedId) return
    const onCameraUpdated = () => {
      void connectSaved(Number(selectedId))
    }
    window.addEventListener("camera-integration-updated", onCameraUpdated)
    return () => window.removeEventListener("camera-integration-updated", onCameraUpdated)
  }, [isOpsAdmin, selectedId, connectSaved])

  const onQuickConnect = async () => {
    if (!qcName.trim()) {
      setError("Server name is required.")
      return
    }
    if (qcMode === "django" && !qcDjango.trim()) {
      setError("Django server URL is required (e.g. 192.168.x.x:8000).")
      return
    }
    if (qcMode === "ml" && !qcMl.trim()) {
      setError("ML server URL is required (e.g. 192.168.x.x:8100).")
      return
    }
    const gen = ++connectGen.current
    setLoadingCameras(true)
    setError(null)
    setStatusMsg(null)
    try {
      const result = await quickConnect({
        name: qcName.trim(),
        connection_mode: qcMode,
        location_code: qcLocation.trim().toUpperCase(),
        base_url: qcMode === "django" ? qcDjango.trim() : "",
        ml_base_url: qcMl.trim() || undefined,
        save: true,
      })
      if (gen !== connectGen.current) return
      setCameras(result.cameras)
      setStatusMsg(
        qcMode === "django"
          ? `City Django “${result.server_name || qcName}” — ${result.count} camera(s); DB stats will feed City Control`
          : `ML node “${result.server_name || qcName}” — ${result.count} camera(s) on this node only`
      )
      await loadServers()
      if (gen !== connectGen.current) return
      if (result.server_id) setSelectedId(String(result.server_id))
    } catch (e) {
      if (gen !== connectGen.current) return
      setCameras([])
      setError(e instanceof Error ? e.message : "Connect failed")
    } finally {
      if (gen === connectGen.current) setLoadingCameras(false)
    }
  }

  const onSaveServer = async () => {
    if (!formName.trim()) {
      setError("Server name is required.")
      return
    }
    if (formMode === "django" && !formDjango.trim()) {
      setError("Django server URL is required.")
      return
    }
    if (formMode === "ml" && !formMl.trim()) {
      setError("ML URL is required.")
      return
    }
    setSaving(true)
    setError(null)
    try {
      const created = await createRemoteServer({
        name: formName.trim(),
        connection_mode: formMode,
        location_code: formLocation.trim().toUpperCase(),
        base_url: formMode === "django" ? formDjango.trim() : undefined,
        ml_base_url: formMl.trim() || undefined,
        is_active: true,
      })
      setShowAdd(false)
      setFormName("")
      setFormDjango("")
      setFormMl("")
      setFormLocation("")
      setFormMode("django")
      await loadServers()
      setSelectedId(String(created.id))
      await connectSaved(created.id)
    } catch (e) {
      setError(e instanceof Error ? e.message : "Save failed")
    } finally {
      setSaving(false)
    }
  }

  const onDelete = async (id: number, name?: string) => {
    const label = name ? `"${name}"` : "this city server"
    if (!window.confirm(`Remove ${label} from Central Ops? Connected cameras will no longer appear.`)) return
    // Stop any in-flight connect/timeout so Remove always feels responsive.
    cancelInFlightConnect()
    setError(null)
    try {
      await deleteRemoteServer(id)
      if (selectedId === String(id)) {
        setSelectedId("")
        setCameras([])
      }
      await loadServers()
      setStatusMsg(`Removed server ${name || id}`)
    } catch (e) {
      setError(e instanceof Error ? e.message : "Delete failed")
    }
  }

  const onRemoveCamera = async (cam: OpsCamera) => {
    if (!selectedId) return
    const label = cam.name || cam.code || "this camera"
    if (
      !window.confirm(
        `Remove ${label} from this server? This deletes it on the remote/local node when possible.`
      )
    ) {
      return
    }
    const key = cam.ml_stream_key || cam.code || String(cam.id)
    setRemovingCameraKey(key)
    setError(null)
    try {
      const result = await removeServerCamera(Number(selectedId), {
        stream_key: cam.ml_stream_key || cam.code,
        camera_id: cam.id,
        code: cam.code,
      })
      setCameras((prev) =>
        prev.filter(
          (row) =>
            row.id !== cam.id &&
            (row.ml_stream_key || row.code) !== (cam.ml_stream_key || cam.code)
        )
      )
      const warn = result.warnings.length ? ` (${result.warnings[0]})` : ""
      setStatusMsg(
        result.removed_remote
          ? `Removed ${label} from server${warn}`
          : `Removed ${label} from hub cache${warn}`
      )
      await loadServers()
    } catch (e) {
      setError(e instanceof Error ? e.message : "Remove camera failed")
    } finally {
      setRemovingCameraKey(null)
    }
  }

  if (!isOpsAdmin) {
    return <Navigate to={ROUTES.DASHBOARD} replace />
  }

  return (
    <ModulePageLayout
      title="Central Ops"
      description="Connect to each ML server (port 8100). Only cameras registered on that ML node are shown."
      breadcrumbs={[{ label: "Central Ops" }]}
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => navigate(ROUTES.OPS_ML_SERVERS)}>
            <Server className="mr-1.5 h-4 w-4" />
            ML Servers
          </Button>
          <Button variant="outline" size="sm" onClick={() => navigate(ROUTES.OPS_CAMERA_DISTRIBUTION)}>
            <LayoutGrid className="mr-1.5 h-4 w-4" />
            Distribution
          </Button>
          <Button variant="outline" size="sm" onClick={() => navigate(ROUTES.ALL_CITIES_CAMERAS)}>
            <LayoutGrid className="mr-1.5 h-4 w-4" />
            All Cities Cameras
          </Button>
          <Button variant="outline" size="sm" onClick={() => setShowAdd((v) => !v)}>
            <Plus className="mr-1.5 h-4 w-4" />
            {showAdd ? "Cancel" : "Add city server"}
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
              <CardTitle className="text-base">Add city server</CardTitle>
            </CardHeader>
            <CardContent className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <Label>Server name</Label>
                <Input
                  value={formName}
                  onChange={(e) => setFormName(e.target.value)}
                  placeholder="Islamabad"
                />
              </div>
              <div className="space-y-2">
                <Label>Mode</Label>
                <Select value={formMode} onValueChange={(v) => setFormMode(v as "django" | "ml")}>
                  <SelectTrigger>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="django">Django (full city stack + DB)</SelectItem>
                    <SelectItem value="ml">ML only (cameras / GPU)</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-2">
                <Label>Location code</Label>
                <Input
                  value={formLocation}
                  onChange={(e) => setFormLocation(e.target.value)}
                  placeholder="DI_KHAN"
                />
              </div>
              {formMode === "django" ? (
                <>
                  <div className="space-y-2">
                    <Label>Django URL</Label>
                    <Input
                      value={formDjango}
                      onChange={(e) => setFormDjango(e.target.value)}
                      placeholder={`${NETWORK_HOST}:8000`}
                    />
                  </div>
                  <div className="space-y-2">
                    <Label>ML URL (optional)</Label>
                    <Input
                      value={formMl}
                      onChange={(e) => setFormMl(e.target.value)}
                      placeholder={`${NETWORK_HOST}:8100`}
                    />
                  </div>
                </>
              ) : (
                <div className="space-y-2">
                  <Label>ML server URL</Label>
                  <Input
                    value={formMl}
                    onChange={(e) => setFormMl(e.target.value)}
                    placeholder={`${NETWORK_HOST}:8100`}
                  />
                  <p className="text-xs text-muted-foreground">Port 8100 added if omitted.</p>
                </div>
              )}
              <div className="sm:col-span-2">
                <Button onClick={() => void onSaveServer()} disabled={saving}>
                  {saving ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Server className="mr-2 h-4 w-4" />}
                  Save & connect
                </Button>
              </div>
            </CardContent>
          </Card>
        ) : null}

        <div className="grid gap-6 lg:grid-cols-[320px_1fr]">
          <div className="space-y-4">
            <Card>
              <CardHeader className="pb-3">
                <CardTitle className="flex items-center gap-2 text-base">
                  <Cable className="h-4 w-4" />
                  Connect city server
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-3">
                <div className="space-y-1.5">
                  <Label className="text-xs">Mode</Label>
                  <Select value={qcMode} onValueChange={(v) => setQcMode(v as "django" | "ml")}>
                    <SelectTrigger>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="django">Django (city DB + cameras)</SelectItem>
                      <SelectItem value="ml">ML only</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
                <div className="space-y-1.5">
                  <Label className="text-xs">Server name</Label>
                  <Input
                    value={qcName}
                    onChange={(e) => setQcName(e.target.value)}
                    placeholder="Islamabad"
                  />
                </div>
                <div className="space-y-1.5">
                  <Label className="text-xs">Location code</Label>
                  <Input
                    value={qcLocation}
                    onChange={(e) => setQcLocation(e.target.value)}
                    placeholder="DI_KHAN"
                  />
                </div>
                {qcMode === "django" ? (
                  <>
                    <div className="space-y-1.5">
                      <Label className="text-xs">Django URL</Label>
                      <Input
                        value={qcDjango}
                        onChange={(e) => setQcDjango(e.target.value)}
                        placeholder={`${NETWORK_HOST}:8000`}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label className="text-xs">ML URL (optional)</Label>
                      <Input
                        value={qcMl}
                        onChange={(e) => setQcMl(e.target.value)}
                        placeholder={`${NETWORK_HOST}:8100`}
                      />
                      <p className="text-[11px] text-muted-foreground">
                        Django mode reads that city’s DB for seizures / detentions / staff.
                      </p>
                    </div>
                  </>
                ) : (
                  <div className="space-y-1.5">
                    <Label className="text-xs">ML server URL</Label>
                    <Input
                      value={qcMl}
                      onChange={(e) => setQcMl(e.target.value)}
                      placeholder={`${NETWORK_HOST}:8100`}
                    />
                    <p className="text-[11px] text-muted-foreground">
                      ML only — cameras from this node’s /live/status.
                    </p>
                  </div>
                )}
                <div className="flex gap-2">
                  <Button className="flex-1" onClick={() => void onQuickConnect()} disabled={loadingCameras}>
                    {loadingCameras ? (
                      <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                    ) : (
                      <Video className="mr-2 h-4 w-4" />
                    )}
                    Connect & show streams
                  </Button>
                  {loadingCameras ? (
                    <Button type="button" variant="outline" onClick={cancelInFlightConnect}>
                      Cancel
                    </Button>
                  ) : null}
                </div>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-3">
                <div className="flex items-center justify-between">
                  <CardTitle className="text-base">Saved city servers</CardTitle>
                  <Button
                    variant="ghost"
                    size="icon"
                    onClick={() => void loadServers()}
                    disabled={loadingServers}
                  >
                    <RefreshCw className={cn("h-4 w-4", loadingServers && "animate-spin")} />
                  </Button>
                </div>
              </CardHeader>
              <CardContent className="space-y-3">
                {servers.length === 0 ? (
                  <p className="text-sm text-muted-foreground">No city servers yet.</p>
                ) : (
                  <>
                    <Select value={selectedId} onValueChange={setSelectedId}>
                      <SelectTrigger>
                        <SelectValue placeholder="Select server" />
                      </SelectTrigger>
                      <SelectContent>
                        {servers.map((s) => (
                          <SelectItem key={s.id} value={String(s.id)}>
                            {s.name} ({s.connection_mode || "ml"})
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>

                    <div className="max-h-56 space-y-2 overflow-y-auto">
                      {servers.map((s) => (
                        <div
                          key={s.id}
                          className={cn(
                            "flex items-center justify-between gap-2 rounded-md border p-2 text-xs",
                            selectedId === String(s.id) && "border-sky-300 bg-sky-50/60"
                          )}
                        >
                          <button
                            type="button"
                            className="min-w-0 flex-1 text-left"
                            onClick={() => setSelectedId(String(s.id))}
                          >
                            <p className="truncate font-medium text-foreground">{s.name}</p>
                            <p className="truncate text-muted-foreground">
                              {s.ml_base_url || s.base_url}
                            </p>
                          </button>
                          <div className="flex shrink-0 items-center gap-1">
                            <Button
                              type="button"
                              variant="ghost"
                              size="icon"
                              className="h-8 w-8"
                              disabled={loadingCameras}
                              onClick={() => void connectSaved(s.id)}
                              title="Fetch cameras"
                            >
                              <Video className="h-4 w-4" />
                            </Button>
                            <Button
                              type="button"
                              variant="ghost"
                              size="icon"
                              className="h-8 w-8 text-destructive hover:text-destructive"
                              onClick={() => void onDelete(s.id, s.name)}
                              title="Remove server"
                            >
                              <Trash2 className="h-4 w-4" />
                            </Button>
                          </div>
                        </div>
                      ))}
                    </div>

                    {selectedServer ? (
                      <div className="space-y-2 rounded-md border p-3 text-xs text-muted-foreground">
                        <div className="flex items-center gap-2">
                          {selectedServer.last_health === "online" ? (
                            <Wifi className="h-3.5 w-3.5 text-emerald-600" />
                          ) : (
                            <WifiOff className="h-3.5 w-3.5 text-amber-600" />
                          )}
                          <span className="font-medium text-foreground">
                            {selectedServer.connection_mode === "django"
                              ? selectedServer.base_url || selectedServer.ml_base_url
                              : selectedServer.ml_base_url || selectedServer.base_url}
                          </span>
                        </div>
                        {selectedServer.last_error ? (
                          <p className="text-red-600">{selectedServer.last_error}</p>
                        ) : null}
                      </div>
                    ) : null}
                    <div className="flex gap-2">
                      <Button
                        className="flex-1"
                        disabled={!selectedId || loadingCameras}
                        onClick={() => selectedId && void connectSaved(Number(selectedId))}
                      >
                        {loadingCameras ? (
                          <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                        ) : (
                          <Video className="mr-2 h-4 w-4" />
                        )}
                        Fetch cameras
                      </Button>
                      {loadingCameras ? (
                        <Button type="button" variant="outline" onClick={cancelInFlightConnect}>
                          Cancel
                        </Button>
                      ) : null}
                      <Button
                        variant="outline"
                        disabled={!selectedId}
                        onClick={() =>
                          selectedId &&
                          void onDelete(Number(selectedId), selectedServer?.name)
                        }
                      >
                        <Trash2 className="mr-2 h-4 w-4" />
                        Remove
                      </Button>
                    </div>
                  </>
                )}
              </CardContent>
            </Card>
          </div>

          <Card>
            <CardHeader className="pb-3">
              <CardTitle className="flex items-center gap-2 text-base">
                <Video className="h-4 w-4" />
                Live streams (this ML server only)
                {cameras.length > 0 ? (
                  <Badge variant="secondary" className="ml-2">
                    {cameras.length}
                  </Badge>
                ) : null}
              </CardTitle>
            </CardHeader>
            <CardContent>
              {loadingCameras ? (
                <div className="flex h-64 items-center justify-center text-muted-foreground">
                  <Loader2 className="mr-2 h-5 w-5 animate-spin" />
                  Loading cameras from ML…
                </div>
              ) : cameras.length === 0 ? (
                <div className="flex h-64 flex-col items-center justify-center gap-2 text-center text-muted-foreground">
                  <Server className="h-10 w-10 opacity-40" />
                  <p>Connect an ML server to see only that node’s registered cameras.</p>
                </div>
              ) : (
                <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
                  {cameras.map((cam) => {
                    const removeKey = cam.ml_stream_key || cam.code || String(cam.id)
                    return (
                      <OpsStreamTile
                        key={`${cam.ml_stream_key}-${cam.code}`}
                        camera={cam}
                        onRemove={() => void onRemoveCamera(cam)}
                        removing={removingCameraKey === removeKey}
                      />
                    )
                  })}
                </div>
              )}
            </CardContent>
          </Card>
        </div>
      </div>
    </ModulePageLayout>
  )
}
