import { useEffect, useMemo, useState } from "react"
import { Link, useNavigate } from "react-router-dom"
import { ArrowRight, DoorOpen, LayoutGrid, List, Loader2, Plus, ScanFace, ShieldAlert, Trash2 } from "lucide-react"
import { ModulePageLayout } from "@/components/dashboard/module-page-layout"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { useToast } from "@/hooks/use-toast"
import { ROUTES, getInfrastructureLaneDevicePath } from "@/routes/config"
import {
  LANE_ROLE_OPTIONS,
  createLaneDevice,
  deleteLaneDevice,
  fetchLaneDevices,
  type LaneAlarm,
  type LaneDevice,
  type LaneRole,
} from "@/lib/lane-devices-api"

function when(iso: string | null) {
  if (!iso) return "—"
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString()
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

function purposeClass(use: LaneDevice["attendance_use"]) {
  if (use === "check_in") return "border-blue-200 bg-blue-50 text-blue-800"
  if (use === "check_out") return "border-indigo-200 bg-indigo-50 text-indigo-800"
  if (use === "premises_entry") return "border-emerald-200 bg-emerald-50 text-emerald-800"
  if (use === "premises_exit") return "border-amber-200 bg-amber-50 text-amber-800"
  return "border-slate-200 bg-slate-50 text-slate-600"
}

function RoleIcon({ role }: { role: LaneRole }) {
  const Icon = role === "walkthrough" ? ShieldAlert : role === "turnstile_face" ? DoorOpen : ScanFace
  return <Icon className="h-5 w-5" />
}

function StatusBadge({ device }: { device: LaneDevice }) {
  return (
    <Badge variant="outline" className={statusClass(device)}>
      {statusLabel(device)}
    </Badge>
  )
}

export default function LaneDevicesPage() {
  const navigate = useNavigate()
  const { toast } = useToast()
  const [devices, setDevices] = useState<LaneDevice[]>([])
  const [alarms, setAlarms] = useState<LaneAlarm[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState("")
  const [view, setView] = useState<"grid" | "list">("list")
  const [search, setSearch] = useState("")
  const [addOpen, setAddOpen] = useState(false)
  const [addRole, setAddRole] = useState<LaneRole>("face_entry")
  const [addName, setAddName] = useState("")
  const [adding, setAdding] = useState(false)
  const [pendingDelete, setPendingDelete] = useState<LaneDevice | null>(null)
  const [deleting, setDeleting] = useState(false)

  useEffect(() => {
    let cancelled = false
    ;(async () => {
      try {
        const data = await fetchLaneDevices()
        if (cancelled) return
        setDevices(data.devices)
        setAlarms(data.alarms)
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : "Could not load lane devices.")
      } finally {
        if (!cancelled) setLoading(false)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [])

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase()
    if (!q) return devices
    return devices.filter((device) =>
      [device.name, device.role_label, device.attendance_label, device.ip_address, device.device_summary]
        .join(" ")
        .toLowerCase()
        .includes(q),
    )
  }, [devices, search])

  const connected = devices.filter((device) => device.is_active && device.last_test_ok === true).length
  const faceReaders = devices.filter((device) => device.accepts_faces).length

  async function confirmDelete() {
    if (!pendingDelete) return
    setDeleting(true)
    try {
      await deleteLaneDevice(pendingDelete.id)
      setDevices((rows) => rows.filter((row) => row.id !== pendingDelete.id))
      toast({ title: "Deleted", description: pendingDelete.name })
      setPendingDelete(null)
    } catch (err) {
      toast({ title: "Could not delete", description: err instanceof Error ? err.message : "", variant: "destructive" })
    } finally {
      setDeleting(false)
    }
  }

  async function onAdd() {
    setAdding(true)
    try {
      const created = await createLaneDevice(addRole, addName.trim())
      setAddOpen(false)
      setAddName("")
      toast({ title: "Added", description: created.name })
      navigate(getInfrastructureLaneDevicePath(created.id))
    } catch (err) {
      toast({ title: "Could not add", description: err instanceof Error ? err.message : "", variant: "destructive" })
    } finally {
      setAdding(false)
    }
  }

  return (
    <ModulePageLayout
      title="Lane Devices"
      description="Access controls, turnstiles, and walk-through gates."
      breadcrumbs={[
        { label: "Infrastructure Monitoring", href: ROUTES.INFRASTRUCTURE_OVERVIEW },
        { label: "Lane Devices" },
      ]}
      actions={
        <Button onClick={() => setAddOpen(true)}>
          <Plus className="mr-1 h-4 w-4" />
          Add machine
        </Button>
      }
    >
      {error && (
        <Alert variant="destructive" className="mb-4">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      {loading ? (
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" />
          Loading lane devices…
        </div>
      ) : (
        <div className="space-y-6">
          <div className="grid gap-3 sm:grid-cols-3">
            <Card>
              <CardHeader className="pb-2">
                <CardDescription>Machines</CardDescription>
                <CardTitle className="text-2xl">{devices.length}</CardTitle>
              </CardHeader>
            </Card>
            <Card>
              <CardHeader className="pb-2">
                <CardDescription>Connected</CardDescription>
                <CardTitle className="text-2xl text-emerald-700">{connected}</CardTitle>
              </CardHeader>
            </Card>
            <Card>
              <CardHeader className="pb-2">
                <CardDescription>Face readers</CardDescription>
                <CardTitle className="text-2xl">{faceReaders}</CardTitle>
              </CardHeader>
            </Card>
          </div>

          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <Input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search name, purpose, or IP"
              className="sm:max-w-xs"
            />
            <div className="flex gap-2">
              <Button size="sm" variant={view === "grid" ? "default" : "outline"} onClick={() => setView("grid")}>
                <LayoutGrid className="mr-1 h-4 w-4" />
                Grid
              </Button>
              <Button size="sm" variant={view === "list" ? "default" : "outline"} onClick={() => setView("list")}>
                <List className="mr-1 h-4 w-4" />
                List
              </Button>
            </div>
          </div>

          {filtered.length === 0 ? (
            <Card>
              <CardContent className="py-12 text-center">
                <p className="text-sm text-muted-foreground">
                  {devices.length === 0 ? "No machines yet. Add the first one." : "No machine matches that search."}
                </p>
                {devices.length === 0 && (
                  <Button className="mt-4" onClick={() => setAddOpen(true)}>
                    <Plus className="mr-1 h-4 w-4" />
                    Add machine
                  </Button>
                )}
              </CardContent>
            </Card>
          ) : view === "grid" ? (
            <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
              {filtered.map((device) => (
                <Card key={device.id} className="flex h-full flex-col">
                  <Link to={getInfrastructureLaneDevicePath(device.id)} className="group block flex-1">
                    <CardHeader className="pb-3">
                      <div className="flex items-start justify-between gap-3">
                        <div className="flex min-w-0 gap-3">
                          <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-muted text-foreground">
                            <RoleIcon role={device.role} />
                          </div>
                          <div className="min-w-0">
                            <CardTitle className="truncate text-base group-hover:text-primary">{device.name}</CardTitle>
                            <CardDescription className="truncate">{device.role_label}</CardDescription>
                          </div>
                        </div>
                        <StatusBadge device={device} />
                      </div>
                    </CardHeader>
                    <CardContent className="space-y-3">
                      {device.accepts_faces && (
                        <Badge variant="outline" className={purposeClass(device.attendance_use)}>
                          {device.attendance_label}
                        </Badge>
                      )}
                      <div>
                        <p className="font-mono text-sm">{device.ip_address ? `${device.ip_address}:${device.port}` : "No IP yet"}</p>
                        <p className="mt-1 line-clamp-2 text-xs text-muted-foreground">
                          {device.device_summary || device.last_test_message || "Open the machine to enter its login."}
                        </p>
                      </div>
                      <p className="flex items-center justify-between text-xs text-muted-foreground">
                        <span>Last check {when(device.last_test_at)}</span>
                        <span className="inline-flex items-center gap-1 text-foreground group-hover:text-primary">
                          Open <ArrowRight className="h-3.5 w-3.5" />
                        </span>
                      </p>
                    </CardContent>
                  </Link>
                  <div className="px-6 pb-4">
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="w-full text-destructive hover:text-destructive"
                      onClick={() => setPendingDelete(device)}
                    >
                      <Trash2 className="h-4 w-4" />
                      Delete
                    </Button>
                  </div>
                </Card>
              ))}
            </div>
          ) : (
            <Card>
              <CardContent className="pt-6">
                <div className="overflow-x-auto">
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>Name</TableHead>
                        <TableHead>Kind</TableHead>
                        <TableHead>Used for</TableHead>
                        <TableHead>IP</TableHead>
                        <TableHead>Status</TableHead>
                        <TableHead>Last check</TableHead>
                        <TableHead />
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {filtered.map((device) => (
                        <TableRow key={device.id}>
                          <TableCell className="font-medium">{device.name}</TableCell>
                          <TableCell>{device.role_label}</TableCell>
                          <TableCell>
                            {device.accepts_faces ? (
                              <Badge variant="outline" className={purposeClass(device.attendance_use)}>
                                {device.attendance_label}
                              </Badge>
                            ) : (
                              "—"
                            )}
                          </TableCell>
                          <TableCell className="font-mono text-xs">{device.ip_address ? `${device.ip_address}:${device.port}` : "—"}</TableCell>
                          <TableCell>
                            <StatusBadge device={device} />
                          </TableCell>
                          <TableCell className="whitespace-nowrap text-xs">{when(device.last_test_at)}</TableCell>
                          <TableCell className="text-right">
                            <div className="flex justify-end gap-2">
                              <Button asChild size="sm" variant="outline">
                                <Link to={getInfrastructureLaneDevicePath(device.id)}>Open</Link>
                              </Button>
                              <Button
                                type="button"
                                size="sm"
                                variant="outline"
                                className="text-destructive hover:text-destructive"
                                onClick={() => setPendingDelete(device)}
                              >
                                <Trash2 className="h-4 w-4" />
                                Delete
                              </Button>
                            </div>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </div>
              </CardContent>
            </Card>
          )}

          <Card>
            <CardHeader>
              <CardTitle>Walk-through gate alarms</CardTitle>
              <CardDescription>Alarms found by a gate check, with the gate name and the reason.</CardDescription>
            </CardHeader>
            <CardContent>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Time</TableHead>
                    <TableHead>Gate</TableHead>
                    <TableHead>Why</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {alarms.length === 0 ? (
                    <TableRow>
                      <TableCell colSpan={3} className="text-muted-foreground">
                        No alarms yet. Open a walk-through gate and use Check alarm.
                      </TableCell>
                    </TableRow>
                  ) : (
                    alarms.map((alarm) => (
                      <TableRow key={alarm.id}>
                        <TableCell className="whitespace-nowrap">{when(alarm.alarmed_at)}</TableCell>
                        <TableCell>
                          <Link className="font-medium hover:underline" to={getInfrastructureLaneDevicePath(alarm.device_id)}>
                            {alarm.device_name}
                          </Link>
                        </TableCell>
                        <TableCell>{alarm.reason}</TableCell>
                      </TableRow>
                    ))
                  )}
                </TableBody>
              </Table>
            </CardContent>
          </Card>
        </div>
      )}

      <AlertDialog open={pendingDelete !== null} onOpenChange={(open) => { if (!open && !deleting) setPendingDelete(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete {pendingDelete?.name}?</AlertDialogTitle>
            <AlertDialogDescription>
              This removes the machine from the list. Attendance and pictures already saved stay.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deleting}>Cancel</AlertDialogCancel>
            <Button type="button" variant="destructive" disabled={deleting} onClick={() => void confirmDelete()}>
              {deleting && <Loader2 className="h-4 w-4 animate-spin" />}
              Delete
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <Dialog open={addOpen} onOpenChange={setAddOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Add a machine</DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1.5">
              <Label>Kind</Label>
              <Select value={addRole} onValueChange={(value) => setAddRole(value as LaneRole)}>
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {LANE_ROLE_OPTIONS.map((option) => (
                    <SelectItem key={option.value} value={option.value}>
                      {option.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1.5">
              <Label>Name</Label>
              <Input
                value={addName}
                placeholder="e.g. Main entrance face, Arch 2, Turnstile B"
                onChange={(e) => setAddName(e.target.value)}
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setAddOpen(false)}>
              Cancel
            </Button>
            <Button disabled={adding} onClick={() => void onAdd()}>
              {adding && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}
              Add
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </ModulePageLayout>
  )
}
