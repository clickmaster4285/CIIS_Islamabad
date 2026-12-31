import { useCallback, useEffect, useState } from "react"
import { Link, useNavigate, useParams } from "react-router-dom"
import { Loader2, RefreshCw, Trash2 } from "lucide-react"
import { ModulePageLayout } from "@/components/dashboard/module-page-layout"
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { Textarea } from "@/components/ui/textarea"
import { useToast } from "@/hooks/use-toast"
import { resolveMediaUrl } from "@/lib/cameras-api"
import { formatWhen } from "@/lib/format-datetime"
import { ROUTES } from "@/routes/config"
import {
  checkLaneAlarm,
  deleteLaneDevice,
  fetchLaneDevice,
  refreshLaneDeviceLogs,
  saveLaneDevice,
  sendLaneFaces,
  testLaneDevice,
  type LaneAlarm,
  type LaneDevice,
  type LaneDeviceInput,
  type LaneDeviceLog,
  type LaneDevicePass,
} from "@/lib/lane-devices-api"

function clock(iso: string | null) {
  if (!iso) return "—"
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })
}

function attendanceStatus(status: string) {
  if (status === "late") return "Late"
  if (status === "present") return "Present"
  if (status === "half_day") return "Half day"
  if (status === "absent") return "Absent"
  return ""
}

function statusLabel(device: LaneDevice) {
  if (!device.is_active) return "Inactive"
  if (device.last_test_ok === true) return "Connected"
  if (device.last_test_ok === false) return "Not connected"
  return "Not checked"
}

function statusClass(device: LaneDevice) {
  if (!device.is_active) return "border-slate-200 bg-slate-100 text-slate-600"
  if (device.last_test_ok === true) return "border-emerald-200 bg-emerald-50 text-emerald-800"
  if (device.last_test_ok === false) return "border-red-200 bg-red-50 text-red-800"
  return "border-amber-200 bg-amber-50 text-amber-800"
}

const USE_HELP: Record<LaneDeviceInput["attendance_use"], string> = {
  check_in: "A face scan saves the check-in time and the picture. It does not mark the person inside or outside the office.",
  check_out: "A face scan saves the check-out time and the picture. It does not mark the person inside or outside the office.",
  premises_entry: "A face scan means the person entered the office, and the picture is saved. It does not change check-in or check-out.",
  premises_exit: "A face scan means the person left the office, and the picture is saved. It does not change check-in or check-out.",
  none: "A face scan saves the picture of the person. It does not change check-in, check-out, or whether they are inside the office.",
}

function draftFrom(device: LaneDevice): LaneDeviceInput {
  return {
    name: device.name,
    ip_address: device.ip_address,
    port: device.port || 80,
    username: device.username,
    password: "",
    is_active: device.is_active,
    attendance_use: device.attendance_use || "none",
    pass_message: device.pass_message || "",
  }
}

export default function LaneDeviceDetailPage() {
  const { id } = useParams()
  const deviceId = Number(id)
  const navigate = useNavigate()
  const { toast } = useToast()
  const [device, setDevice] = useState<LaneDevice | null>(null)
  const [draft, setDraft] = useState<LaneDeviceInput | null>(null)
  const [logs, setLogs] = useState<LaneDeviceLog[]>([])
  const [passes, setPasses] = useState<LaneDevicePass[]>([])
  const [alarms, setAlarms] = useState<LaneAlarm[]>([])
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState("")
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [error, setError] = useState("")

  const load = useCallback(async () => {
    if (!Number.isFinite(deviceId)) {
      setError("This machine was not found.")
      setLoading(false)
      return
    }
    setLoading(true)
    setError("")
    try {
      const data = await fetchLaneDevice(deviceId)
      setDevice(data.device)
      setDraft(draftFrom(data.device))
      setLogs(data.logs)
      setPasses(data.passes || [])
      setAlarms(data.alarms)
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load this machine.")
    } finally {
      setLoading(false)
    }
  }, [deviceId])

  useEffect(() => {
    void load()
  }, [load])

  async function persist() {
    if (!device || !draft) throw new Error("Nothing to save.")
    const saved = await saveLaneDevice(device.id, draft)
    setDevice(saved)
    setDraft((prev) => (prev ? { ...prev, password: "" } : prev))
    return saved
  }

  async function run(kind: string, action: () => Promise<void>) {
    setBusy(kind)
    try {
      await action()
    } catch (err) {
      toast({ title: "Action failed", description: err instanceof Error ? err.message : "", variant: "destructive" })
    } finally {
      setBusy("")
    }
  }

  async function onSave() {
    await run("save", async () => {
      const saved = await persist()
      toast({ title: "Saved", description: saved.name })
      await load()
    })
  }

  async function onTest() {
    await run("test", async () => {
      await persist()
      const result = await testLaneDevice(deviceId)
      setDevice(result.device)
      toast({ title: result.ok ? "Connected" : "Not connected", description: result.message })
      await load()
    })
  }

  async function onAlarm() {
    await run("alarm", async () => {
      await persist()
      const result = await checkLaneAlarm(deviceId)
      toast({ title: result.alarming ? "Gate is alarming" : "Alarm check", description: result.message })
      await load()
    })
  }

  async function onFaces() {
    await run("faces", async () => {
      await persist()
      const result = await sendLaneFaces(deviceId)
      toast({ title: result.ok ? "Faces sent" : "Faces not sent", description: result.message })
      await load()
    })
  }

  async function onLogs() {
    await run("logs", async () => {
      const result = await refreshLaneDeviceLogs(deviceId)
      setLogs(result.logs)
      setPasses(result.passes || [])
      toast({ title: result.ok ? "Logs read" : "Logs not read", description: result.message })
    })
  }

  async function onRemove() {
    if (!device) return
    await run("remove", async () => {
      await deleteLaneDevice(device.id)
      toast({ title: "Deleted", description: device.name })
      navigate(ROUTES.INFRASTRUCTURE_LANE_DEVICES)
    })
  }

  return (
    <ModulePageLayout
      title={device?.name || "LAN device"}
      description={device?.role_label || "Machine detail and logs"}
      breadcrumbs={[
        { label: "Infrastructure Monitoring", href: ROUTES.INFRASTRUCTURE_OVERVIEW },
        { label: "LAN Devices", href: ROUTES.INFRASTRUCTURE_LANE_DEVICES },
        { label: device?.name || "Detail" },
      ]}
      actions={
        <Button asChild variant="outline">
          <Link to={ROUTES.INFRASTRUCTURE_LANE_DEVICES}>Back to list</Link>
        </Button>
      }
    >
      {error && (
        <Alert variant="destructive" className="mb-4">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      {loading || !device || !draft ? (
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" />
          Loading machine…
        </div>
      ) : (
        <div className="space-y-6">
          <Card>
            <CardContent className="flex flex-col gap-4 p-4 sm:flex-row sm:items-center sm:justify-between">
              <div className="min-w-0 space-y-2">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge variant="outline" className={statusClass(device)}>
                    {statusLabel(device)}
                  </Badge>
                  {device.accepts_faces && (
                    <Badge variant="outline">{device.attendance_label}</Badge>
                  )}
                </div>
                <p className="font-mono text-sm">{device.ip_address ? `${device.ip_address}:${device.port}` : "No IP yet"}</p>
                <p className="text-sm text-muted-foreground">
                  {device.last_test_message || device.device_summary || "Save the login, then check the connection."}
                </p>
              </div>
              <div className="text-sm text-muted-foreground sm:text-right">
                <p>Last check</p>
                <p className="font-medium text-foreground">{formatWhen(device.last_test_at)}</p>
              </div>
            </CardContent>
          </Card>

          <div className="grid gap-6 xl:grid-cols-[minmax(0,1.4fr)_minmax(280px,0.8fr)]">
            <Card>
              <CardHeader>
                <CardTitle>Connection</CardTitle>
                <CardDescription>Name, address, and login for this machine.</CardDescription>
              </CardHeader>
              <CardContent className="grid gap-3 sm:grid-cols-2">
                <div className="space-y-1.5 sm:col-span-2">
                  <Label>Name</Label>
                  <Input value={draft.name} onChange={(e) => setDraft({ ...draft, name: e.target.value })} />
                </div>
                <div className="space-y-1.5">
                  <Label>IP address</Label>
                  <Input value={draft.ip_address} onChange={(e) => setDraft({ ...draft, ip_address: e.target.value })} />
                </div>
                <div className="space-y-1.5">
                  <Label>Port</Label>
                  <Input
                    type="number"
                    min={1}
                    max={65535}
                    value={draft.port}
                    onChange={(e) => setDraft({ ...draft, port: Number(e.target.value) || 80 })}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label>Username</Label>
                  <Input value={draft.username} onChange={(e) => setDraft({ ...draft, username: e.target.value })} />
                </div>
                <div className="space-y-1.5">
                  <Label>Password</Label>
                  <Input
                    type="password"
                    value={draft.password}
                    placeholder={device.has_password ? "Saved. Leave blank to keep it." : "Device password"}
                    autoComplete="new-password"
                    onChange={(e) => setDraft({ ...draft, password: e.target.value })}
                  />
                </div>
                <div className="flex items-center justify-between gap-3 rounded-lg border px-3 py-2 sm:col-span-2">
                  <div>
                    <Label>Active</Label>
                    <p className="text-xs text-muted-foreground">Inactive machines are not read for pictures or attendance.</p>
                  </div>
                  <Switch checked={draft.is_active} onCheckedChange={(checked) => setDraft({ ...draft, is_active: checked })} />
                </div>
                <div className="sm:col-span-2">
                  <Button disabled={!!busy} onClick={() => void onSave()}>
                    {busy === "save" && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}
                    Save
                  </Button>
                </div>
              </CardContent>
            </Card>

            <div className="space-y-6">
              {device.accepts_faces && (
                <Card>
                  <CardHeader>
                    <CardTitle>What this reader is for</CardTitle>
                    <CardDescription>Every reader still saves the picture of the person.</CardDescription>
                  </CardHeader>
                  <CardContent className="space-y-3">
                    <Select
                      value={draft.attendance_use}
                      onValueChange={(value) =>
                        setDraft({
                          ...draft,
                          attendance_use:
                            value === "check_in" ||
                            value === "check_out" ||
                            value === "premises_entry" ||
                            value === "premises_exit" ||
                            value === "none"
                              ? value
                              : "none",
                        })
                      }
                    >
                      <SelectTrigger>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="none">Not used for attendance</SelectItem>
                        <SelectItem value="check_in">Check-in</SelectItem>
                        <SelectItem value="check_out">Check-out</SelectItem>
                        <SelectItem value="premises_entry">Office premises entry</SelectItem>
                        <SelectItem value="premises_exit">Left the office</SelectItem>
                      </SelectContent>
                    </Select>
                    <p className="text-sm text-muted-foreground">{USE_HELP[draft.attendance_use]}</p>
                    <div className="space-y-1.5 border-t pt-3">
                      <Label htmlFor="pass-message">Notification message</Label>
                      <Textarea
                        id="pass-message"
                        rows={3}
                        maxLength={300}
                        placeholder={"{name} entered CAU facility\nAssigned system: {system}"}
                        value={draft.pass_message}
                        onChange={(e) => setDraft({ ...draft, pass_message: e.target.value })}
                      />
                      <p className="text-xs text-muted-foreground">
                        Shown when an employee&apos;s face is scanned here. {"{name}"} becomes the employee&apos;s name and{" "}
                        {"{system}"} their assigned system. Leave empty for the usual message.
                      </p>
                    </div>
                  </CardContent>
                </Card>
              )}

              <Card>
                <CardHeader>
                  <CardTitle>Actions</CardTitle>
                </CardHeader>
                <CardContent className="flex flex-col gap-2">
                  <Button variant="outline" disabled={!!busy} onClick={() => void onTest()}>
                    {busy === "test" && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}
                    Check connection
                  </Button>
                  {device.accepts_faces && (
                    <Button variant="outline" disabled={!!busy} onClick={() => void onFaces()}>
                      {busy === "faces" && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}
                      Send faces
                    </Button>
                  )}
                  {device.reports_alarms && (
                    <Button variant="outline" disabled={!!busy} onClick={() => void onAlarm()}>
                      {busy === "alarm" && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}
                      Check alarm
                    </Button>
                  )}
                  <Button variant="outline" disabled={!!busy} onClick={() => void onLogs()}>
                    {busy === "logs" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-1 h-4 w-4" />}
                    Read logs
                  </Button>
                  <Button variant="outline" className="text-destructive hover:text-destructive" disabled={!!busy} onClick={() => setConfirmDelete(true)}>
                    <Trash2 className="mr-1 h-4 w-4" />
                    Delete
                  </Button>
                </CardContent>
              </Card>
            </div>
          </div>

          {device.accepts_faces && (
            <Card>
              <CardHeader>
                <CardTitle>Attendance and pictures</CardTitle>
                <CardDescription>
                  People seen by this access control, the picture it took, and that day’s check-in and check-out.
                </CardDescription>
              </CardHeader>
              <CardContent>
                {passes.length === 0 ? (
                  <p className="text-sm text-muted-foreground">
                    No face scans from this machine yet. After someone is scanned, use Read logs.
                  </p>
                ) : (
                  <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
                    {passes.map((pass) => (
                      <div key={pass.id} className="flex gap-3 rounded-lg border p-3">
                        {pass.image ? (
                          <a href={resolveMediaUrl(pass.image)} target="_blank" rel="noreferrer" className="shrink-0">
                            <img
                              src={resolveMediaUrl(pass.image)}
                              alt=""
                              className="h-24 w-20 rounded border object-cover"
                            />
                          </a>
                        ) : (
                          <div className="flex h-24 w-20 shrink-0 items-center justify-center rounded border border-dashed px-1 text-center text-[10px] text-muted-foreground">
                            No picture
                          </div>
                        )}
                        <div className="min-w-0 space-y-1">
                          <p className="truncate font-medium">{pass.staff_name || "Unknown"}</p>
                          <p className="text-sm">{formatWhen(pass.seen_at)}</p>
                          <Badge variant="outline">{pass.label}</Badge>
                          <p className="text-xs text-muted-foreground">
                            Check-in {clock(pass.check_in)} · Check-out {clock(pass.check_out)}
                          </p>
                          {attendanceStatus(pass.status) ? (
                            <p className="text-xs">{attendanceStatus(pass.status)}</p>
                          ) : null}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </CardContent>
            </Card>
          )}

          <Card>
            <CardHeader className="flex flex-row items-start justify-between gap-3">
              <div>
                <CardTitle>Logs</CardTitle>
                <CardDescription>Checks from this panel, and events read from the machine.</CardDescription>
              </div>
              <Button size="sm" variant="outline" disabled={!!busy} onClick={() => void onLogs()}>
                {busy === "logs" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-1 h-4 w-4" />}
                Read logs
              </Button>
            </CardHeader>
            <CardContent>
              <div className="max-h-[480px] overflow-auto rounded-lg border">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Time</TableHead>
                      <TableHead>From</TableHead>
                      <TableHead>Log</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {logs.length === 0 ? (
                      <TableRow>
                        <TableCell colSpan={3} className="text-muted-foreground">
                          No logs yet. Check the connection, or use Read logs.
                        </TableCell>
                      </TableRow>
                    ) : (
                      logs.map((row) => (
                        <TableRow key={row.id}>
                          <TableCell className="whitespace-nowrap align-top text-xs">{formatWhen(row.logged_at)}</TableCell>
                          <TableCell className="align-top">
                            <Badge variant="outline">{row.source === "device" ? "Machine" : "Panel"}</Badge>
                          </TableCell>
                          <TableCell className={row.level === "error" ? "text-destructive" : row.level === "warning" ? "text-amber-700" : ""}>
                            {row.message}
                          </TableCell>
                        </TableRow>
                      ))
                    )}
                  </TableBody>
                </Table>
              </div>
            </CardContent>
          </Card>

          {device.reports_alarms && (
            <Card>
              <CardHeader>
                <CardTitle>Alarms</CardTitle>
                <CardDescription>Reasons stored for this walk-through gate.</CardDescription>
              </CardHeader>
              <CardContent>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Time</TableHead>
                      <TableHead>Why</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {alarms.length === 0 ? (
                      <TableRow>
                        <TableCell colSpan={2} className="text-muted-foreground">
                          No alarms stored for this gate.
                        </TableCell>
                      </TableRow>
                    ) : (
                      alarms.map((alarm) => (
                        <TableRow key={alarm.id}>
                          <TableCell className="whitespace-nowrap">{formatWhen(alarm.alarmed_at)}</TableCell>
                          <TableCell>{alarm.reason}</TableCell>
                        </TableRow>
                      ))
                    )}
                  </TableBody>
                </Table>
              </CardContent>
            </Card>
          )}

          <AlertDialog open={confirmDelete} onOpenChange={(open) => { if (!open && busy !== "remove") setConfirmDelete(false) }}>
            <AlertDialogContent>
              <AlertDialogHeader>
                <AlertDialogTitle>Delete {device.name}?</AlertDialogTitle>
                <AlertDialogDescription>
                  This removes the machine from the list. Attendance and pictures already saved stay.
                </AlertDialogDescription>
              </AlertDialogHeader>
              <AlertDialogFooter>
                <AlertDialogCancel disabled={busy === "remove"}>Cancel</AlertDialogCancel>
                <Button
                  type="button"
                  variant="destructive"
                  disabled={busy === "remove"}
                  onClick={() => {
                    setConfirmDelete(false)
                    void onRemove()
                  }}
                >
                  {busy === "remove" && <Loader2 className="h-4 w-4 animate-spin" />}
                  Delete
                </Button>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>
        </div>
      )}
    </ModulePageLayout>
  )
}
