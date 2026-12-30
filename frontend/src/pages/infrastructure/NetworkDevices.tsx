import { useCallback, useEffect, useMemo, useState } from "react"
import {
  Boxes,
  Loader2,
  Network,
  Pencil,
  Plus,
  RefreshCw,
  Router,
  Search,
  Shield,
  Trash2,
  Wifi,
} from "lucide-react"
import {
  Dialog,
  DialogContent,
  DialogDescription,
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
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import {
  createInfraDevice,
  deleteInfraDevice,
  fetchInfraDevices,
  fetchInfraSites,
  probeInfraDevice,
  refreshInfraMonitoring,
  updateInfraDevice,
  type DeviceStatus,
  type InfraDevice,
  type InfraSite,
  type SnmpVersion,
} from "@/lib/infrastructure-api"
import { cn } from "@/lib/utils"

type NetworkRole = "switch" | "router" | "firewall" | "ap" | "other"

const ROLES: {
  id: NetworkRole
  label: string
  hint: string
  icon: typeof Network
}[] = [
  { id: "switch", label: "Switch", hint: "Access, PoE, or core switch", icon: Network },
  { id: "router", label: "Router", hint: "Edge, WAN, or core router", icon: Router },
  { id: "firewall", label: "Firewall", hint: "Perimeter or internal firewall", icon: Shield },
  { id: "ap", label: "Access point", hint: "Wireless access point", icon: Wifi },
  { id: "other", label: "Other", hint: "Any other network appliance", icon: Boxes },
]

const ROLE_LABEL: Record<string, string> = {
  switch: "Switch",
  router: "Router",
  firewall: "Firewall",
  ap: "Access point",
  other: "Other",
}

type FormState = {
  role: NetworkRole
  name: string
  site: string
  install_location: string
  manufacturer: string
  model_number: string
  serial_number: string
  asset_tag: string
  ip_address: string
  port: string
  mac_address: string
  use_snmp: boolean
  snmp_version: SnmpVersion
  snmp_community: string
  snmp_port: string
  username: string
  password: string
  poll_interval_sec: string
  is_active: boolean
  notes: string
}

function emptyForm(role: NetworkRole = "switch"): FormState {
  return {
    role,
    name: "",
    site: "",
    install_location: "",
    manufacturer: "",
    model_number: "",
    serial_number: "",
    asset_tag: "",
    ip_address: "",
    port: role === "firewall" ? "443" : "",
    mac_address: "",
    use_snmp: true,
    snmp_version: "v2c",
    snmp_community: "",
    snmp_port: "161",
    username: "",
    password: "",
    poll_interval_sec: "60",
    is_active: true,
    notes: "",
  }
}

function deviceToForm(device: InfraDevice): FormState {
  const role = (["switch", "router", "firewall", "ap", "other"] as NetworkRole[]).includes(
    device.network_role as NetworkRole,
  )
    ? (device.network_role as NetworkRole)
    : "other"
  return {
    role,
    name: device.name,
    site: device.site != null ? String(device.site) : "",
    install_location: device.install_location || "",
    manufacturer: device.manufacturer || "",
    model_number: device.model_number || "",
    serial_number: device.serial_number || "",
    asset_tag: device.asset_tag || "",
    ip_address: device.ip_address || "",
    port: device.port != null ? String(device.port) : "",
    mac_address: device.mac_address || "",
    use_snmp: device.supports_snmp || device.primary_protocol === "snmp",
    snmp_version: device.snmp_version || "v2c",
    snmp_community: "",
    snmp_port: String(device.snmp_port || 161),
    username: device.username || "",
    password: "",
    poll_interval_sec: String(device.poll_interval_sec || 60),
    is_active: device.is_active,
    notes: device.notes || "",
  }
}

function statusClass(status: DeviceStatus) {
  if (status === "online") return "bg-[#E8F8F0] text-[#0E8A58]"
  if (status === "offline" || status === "fault") return "bg-[#FDECEE] text-[#D7263D]"
  if (status === "degraded") return "bg-[#FFF4E5] text-[#C56A00]"
  return "bg-[#F2F5F8] text-[#607DA5]"
}

function roleOf(device: InfraDevice): NetworkRole {
  return (["switch", "router", "firewall", "ap", "other"] as NetworkRole[]).includes(
    device.network_role as NetworkRole,
  )
    ? (device.network_role as NetworkRole)
    : "other"
}

export default function NetworkDevicesPage() {
  const [devices, setDevices] = useState<InfraDevice[]>([])
  const [sites, setSites] = useState<InfraSite[]>([])
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [search, setSearch] = useState("")
  const [roleFilter, setRoleFilter] = useState<"all" | NetworkRole>("all")
  const [dialogOpen, setDialogOpen] = useState(false)
  const [editing, setEditing] = useState<InfraDevice | null>(null)
  const [form, setForm] = useState<FormState>(() => emptyForm())
  const [formError, setFormError] = useState<string | null>(null)

  const load = useCallback(async () => {
    setError(null)
    try {
      const [rows, siteList] = await Promise.all([
        fetchInfraDevices({ device_type: "network" }),
        fetchInfraSites(),
      ])
      setDevices(rows)
      setSites(siteList.filter((site) => site.is_active))
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load network devices")
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
    const id = window.setInterval(() => void load(), 20000)
    return () => window.clearInterval(id)
  }, [load])

  const filtered = useMemo(() => {
    const query = search.trim().toLowerCase()
    return devices.filter((device) => {
      if (roleFilter !== "all" && roleOf(device) !== roleFilter) return false
      if (!query) return true
      return [device.name, device.ip_address, device.manufacturer, device.model_number, device.install_location, ROLE_LABEL[roleOf(device)]]
        .filter(Boolean)
        .some((value) => String(value).toLowerCase().includes(query))
    })
  }, [devices, roleFilter, search])

  const online = devices.filter((device) => device.status === "online").length
  const offline = devices.filter((device) => device.status === "offline" || device.status === "fault").length

  const openCreate = () => {
    setEditing(null)
    setForm(emptyForm())
    setFormError(null)
    setDialogOpen(true)
  }

  const openEdit = (device: InfraDevice) => {
    setEditing(device)
    setForm(deviceToForm(device))
    setFormError(null)
    setDialogOpen(true)
  }

  const save = async () => {
    if (!form.name.trim()) {
      setFormError("Enter a device name.")
      return
    }
    if (!form.ip_address.trim()) {
      setFormError("Enter the management IP address.")
      return
    }
    if (form.use_snmp && form.snmp_version !== "v3" && !form.snmp_community.trim() && !editing) {
      setFormError("Enter the SNMP community.")
      return
    }
    setSaving(true)
    setFormError(null)
    const port = Number(form.port)
    const snmpPort = Number(form.snmp_port)
    const interval = Number(form.poll_interval_sec)
    try {
      const payload = {
        device_type: "network" as const,
        name: form.name.trim(),
        site: form.site ? Number(form.site) : null,
        install_location: form.install_location.trim(),
        manufacturer: form.manufacturer.trim(),
        model_number: form.model_number.trim(),
        serial_number: form.serial_number.trim(),
        asset_tag: form.asset_tag.trim(),
        ip_address: form.ip_address.trim(),
        port: Number.isFinite(port) && form.port.trim() ? port : null,
        mac_address: form.mac_address.trim(),
        network_role: form.role,
        primary_protocol: form.use_snmp ? ("snmp" as const) : ("icmp" as const),
        secondary_protocol: form.use_snmp ? ("icmp" as const) : ("none" as const),
        supports_snmp: form.use_snmp,
        supports_modbus: false,
        supports_onvif: false,
        supports_rtsp: false,
        snmp_version: form.snmp_version,
        snmp_port: Number.isFinite(snmpPort) ? snmpPort : 161,
        username: form.username.trim(),
        poll_interval_sec: Number.isFinite(interval) ? interval : 60,
        is_active: form.is_active,
        notes: form.notes.trim(),
        ...(form.snmp_community.trim() ? { snmp_community: form.snmp_community.trim() } : {}),
        ...(form.password ? { password: form.password } : {}),
      }
      if (editing) await updateInfraDevice(editing.id, payload)
      else await createInfraDevice(payload)
      setDialogOpen(false)
      await load()
    } catch (err) {
      setFormError(err instanceof Error ? err.message : "Could not save the device")
    } finally {
      setSaving(false)
    }
  }

  const remove = async (device: InfraDevice) => {
    if (!window.confirm(`Delete ${device.name}?`)) return
    try {
      await deleteInfraDevice(device.id)
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not delete the device")
    }
  }

  const poll = async (device: InfraDevice) => {
    try {
      await probeInfraDevice(device.id)
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : "Poll failed")
    }
  }

  const refreshAll = async () => {
    setLoading(true)
    try {
      await refreshInfraMonitoring()
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : "Refresh failed")
      setLoading(false)
    }
  }

  const selectedRole = ROLES.find((role) => role.id === form.role) || ROLES[0]

  return (
    <div className="flex w-full min-w-0 max-w-full flex-col gap-4">
      <div className="flex flex-col gap-3 lg:flex-row lg:items-start lg:justify-between">
        <div className="flex min-w-0 items-start gap-2.5">
          <div className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-[#EAF3FC]">
            <Network className="h-[18px] w-[18px] text-[#0875E1]" />
          </div>
          <div className="min-w-0">
            <p className="text-[11px] font-semibold uppercase tracking-wide text-[#90A7C4]">Infrastructure Monitoring</p>
            <h1 className="text-[22px] font-bold tracking-tight text-[#102C55]">Network devices</h1>
            <p className="mt-0.5 text-[13px] text-[#607DA5]">
              Switches, routers, firewalls, access points, and other network appliances.
            </p>
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            onClick={() => void refreshAll()}
            className="inline-flex h-9 items-center gap-1.5 rounded-lg border border-[#D9E6F5] bg-white px-3 text-[13px] font-medium text-[#102C55] hover:bg-[#F7FAFD]"
          >
            <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} />
            Poll now
          </button>
          <button
            type="button"
            onClick={openCreate}
            className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-[#0875E1] px-3 text-[13px] font-semibold text-white hover:bg-[#0664c4]"
          >
            <Plus className="h-3.5 w-3.5" />
            Add network device
          </button>
        </div>
      </div>

      {error ? (
        <div className="rounded-[10px] border border-[#F5C2C7] bg-[#FDECEE] px-3 py-2 text-[13px] text-[#D7263D]">{error}</div>
      ) : null}

      <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
        {[
          ["Devices", devices.length],
          ["Online", online],
          ["Offline", offline],
          ["Showing", filtered.length],
        ].map(([label, value]) => (
          <div key={String(label)} className="rounded-[10px] border border-[#D9E6F5] bg-white px-3.5 py-3 shadow-[0_1px_2px_rgba(16,44,85,0.04)]">
            <p className="text-[12px] font-medium text-[#607DA5]">{label}</p>
            <p className="mt-2 text-[26px] font-bold leading-none tracking-tight text-[#102C55]">{value}</p>
          </div>
        ))}
      </div>

      <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            onClick={() => setRoleFilter("all")}
            className={cn(
              "h-8 rounded-full border px-3 text-[12px] font-semibold",
              roleFilter === "all" ? "border-[#0875E1] bg-[#0875E1] text-white" : "border-[#D9E6F5] bg-white text-[#102C55]",
            )}
          >
            All
          </button>
          {ROLES.map((role) => (
            <button
              key={role.id}
              type="button"
              onClick={() => setRoleFilter(role.id)}
              className={cn(
                "h-8 rounded-full border px-3 text-[12px] font-semibold",
                roleFilter === role.id ? "border-[#0875E1] bg-[#0875E1] text-white" : "border-[#D9E6F5] bg-white text-[#102C55]",
              )}
            >
              {role.label}
            </button>
          ))}
        </div>
        <label className="relative block w-full lg:w-[260px]">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[#607DA5]" />
          <input
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search name, IP, model"
            className="h-9 w-full rounded-lg border border-[#D9E6F5] bg-white pl-8 pr-3 text-[13px] text-[#102C55] outline-none placeholder:text-[#90A7C4] focus:border-[#0875E1]"
          />
        </label>
      </div>

      <div className="overflow-hidden rounded-[12px] border border-[#D9E6F5] bg-white shadow-[0_1px_2px_rgba(16,44,85,0.04)]">
        {loading && devices.length === 0 ? (
          <div className="flex items-center justify-center gap-2 py-16 text-[13px] text-[#607DA5]">
            <Loader2 className="h-4 w-4 animate-spin" />
            Loading network devices…
          </div>
        ) : filtered.length === 0 ? (
          <div className="px-4 py-14 text-center">
            <p className="text-[15px] font-semibold text-[#102C55]">No network devices yet</p>
            <p className="mt-1 text-[13px] text-[#607DA5]">Add a switch, router, firewall, access point, or other appliance.</p>
            <button
              type="button"
              onClick={openCreate}
              className="mt-4 inline-flex h-9 items-center gap-1.5 rounded-lg bg-[#0875E1] px-3 text-[13px] font-semibold text-white"
            >
              <Plus className="h-3.5 w-3.5" />
              Add network device
            </button>
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[860px] text-left">
              <thead>
                <tr className="bg-[#F2F7FC] text-[11px] font-semibold uppercase tracking-wide text-[#607DA5]">
                  <th className="px-4 py-2.5">Device</th>
                  <th className="px-3 py-2.5">Type</th>
                  <th className="px-3 py-2.5">Address</th>
                  <th className="px-3 py-2.5">Monitor</th>
                  <th className="px-3 py-2.5">Status</th>
                  <th className="px-3 py-2.5">Location</th>
                  <th className="px-4 py-2.5 text-right">Actions</th>
                </tr>
              </thead>
              <tbody>
                {filtered.map((device) => {
                  const role = ROLES.find((item) => item.id === roleOf(device)) || ROLES[4]
                  const Icon = role.icon
                  return (
                    <tr key={device.id} className="border-t border-[#E8F0FA]">
                      <td className="px-4 py-3">
                        <div className="flex items-start gap-2.5">
                          <span className="mt-0.5 flex h-8 w-8 items-center justify-center rounded-lg bg-[#F2F7FC] text-[#0875E1]">
                            <Icon className="h-4 w-4" />
                          </span>
                          <div>
                            <p className="text-[13px] font-semibold text-[#102C55]">{device.name}</p>
                            <p className="text-[12px] text-[#607DA5]">
                              {[device.manufacturer, device.model_number].filter(Boolean).join(" ") || "Model not entered"}
                            </p>
                          </div>
                        </div>
                      </td>
                      <td className="px-3 py-3 text-[13px] text-[#102C55]">{role.label}</td>
                      <td className="px-3 py-3">
                        <p className="font-mono text-[13px] text-[#102C55]">{device.ip_address || "—"}</p>
                        <p className="text-[11px] text-[#90A7C4]">{device.mac_address || "No MAC"}</p>
                      </td>
                      <td className="px-3 py-3 text-[12px] text-[#607DA5]">
                        {device.supports_snmp || device.primary_protocol === "snmp" ? "SNMP + ping" : "Ping"}
                      </td>
                      <td className="px-3 py-3">
                        <span className={cn("inline-flex rounded-full px-2 py-0.5 text-[11px] font-semibold", statusClass(device.status))}>
                          {device.status_label}
                        </span>
                        {device.last_error ? (
                          <p className="mt-1 max-w-[180px] truncate text-[11px] text-[#C56A00]" title={device.last_error}>
                            {device.last_error}
                          </p>
                        ) : null}
                      </td>
                      <td className="px-3 py-3 text-[12px] text-[#607DA5]">
                        <p>{device.site_name || "No site"}</p>
                        <p>{device.install_location || "—"}</p>
                      </td>
                      <td className="px-4 py-3">
                        <div className="flex justify-end gap-1">
                          <button type="button" onClick={() => void poll(device)} className="h-8 rounded-md border border-[#D9E6F5] px-2 text-[12px] font-medium text-[#102C55]">
                            Poll
                          </button>
                          <button type="button" onClick={() => openEdit(device)} className="flex h-8 w-8 items-center justify-center rounded-md text-[#607DA5] hover:bg-[#F7FAFD]" aria-label={`Edit ${device.name}`}>
                            <Pencil className="h-4 w-4" />
                          </button>
                          <button type="button" onClick={() => void remove(device)} className="flex h-8 w-8 items-center justify-center rounded-md text-[#D7263D] hover:bg-[#FDECEE]" aria-label={`Delete ${device.name}`}>
                            <Trash2 className="h-4 w-4" />
                          </button>
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent className="flex max-h-[90vh] flex-col gap-0 overflow-hidden p-0 sm:max-w-3xl">
          <DialogHeader className="border-b border-[#E8F0FA] px-6 py-4 pr-12">
            <DialogTitle>{editing ? "Edit network device" : "Add network device"}</DialogTitle>
            <DialogDescription>
              Choose the appliance type first. The form is for switches, routers, firewalls, access points, and other network devices.
            </DialogDescription>
          </DialogHeader>

          <div className="space-y-5 overflow-y-auto px-6 py-4">
            {formError ? (
              <div className="rounded-[10px] border border-[#F5C2C7] bg-[#FDECEE] px-3 py-2 text-[13px] text-[#D7263D]">{formError}</div>
            ) : null}
            <section>
              <p className="mb-2 text-[12px] font-semibold uppercase tracking-wide text-[#90A7C4]">1. Device type</p>
              <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-5">
                {ROLES.map((role) => {
                  const Icon = role.icon
                  const active = form.role === role.id
                  return (
                    <button
                      key={role.id}
                      type="button"
                      onClick={() =>
                        setForm((current) => ({
                          ...current,
                          role: role.id,
                          port:
                            role.id === "firewall"
                              ? current.port || "443"
                              : current.role === "firewall" && current.port === "443"
                                ? ""
                                : current.port,
                        }))
                      }
                      className={cn(
                        "rounded-[10px] border px-3 py-3 text-left",
                        active ? "border-[#0875E1] bg-[#F2F7FC]" : "border-[#D9E6F5] bg-white hover:bg-[#F7FAFD]",
                      )}
                    >
                      <Icon className={cn("h-4 w-4", active ? "text-[#0875E1]" : "text-[#607DA5]")} />
                      <p className="mt-2 text-[13px] font-semibold text-[#102C55]">{role.label}</p>
                      <p className="mt-0.5 text-[11px] leading-snug text-[#607DA5]">{role.hint}</p>
                    </button>
                  )
                })}
              </div>
            </section>

            <section className="grid gap-3 sm:grid-cols-2">
              <p className="text-[12px] font-semibold uppercase tracking-wide text-[#90A7C4] sm:col-span-2">2. {selectedRole.label} details</p>
              <div className="space-y-1.5 sm:col-span-2">
                <Label>Name</Label>
                <Input value={form.name} onChange={(event) => setForm((current) => ({ ...current, name: event.target.value }))} placeholder={`e.g. Core ${selectedRole.label.toLowerCase()}`} />
              </div>
              <div className="space-y-1.5">
                <Label>Site</Label>
                <Select value={form.site || "__none__"} onValueChange={(value) => setForm((current) => ({ ...current, site: value === "__none__" ? "" : value }))}>
                  <SelectTrigger>
                    <SelectValue placeholder="Select site" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="__none__">No site</SelectItem>
                    {sites.map((site) => (
                      <SelectItem key={site.id} value={String(site.id)}>
                        {site.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-1.5">
                <Label>Rack or room</Label>
                <Input value={form.install_location} onChange={(event) => setForm((current) => ({ ...current, install_location: event.target.value }))} placeholder="Server room, rack A" />
              </div>
              <div className="space-y-1.5">
                <Label>Manufacturer</Label>
                <Input value={form.manufacturer} onChange={(event) => setForm((current) => ({ ...current, manufacturer: event.target.value }))} placeholder="Cisco, Huawei, Fortinet" />
              </div>
              <div className="space-y-1.5">
                <Label>Model</Label>
                <Input value={form.model_number} onChange={(event) => setForm((current) => ({ ...current, model_number: event.target.value }))} />
              </div>
              <div className="space-y-1.5">
                <Label>Serial number</Label>
                <Input value={form.serial_number} onChange={(event) => setForm((current) => ({ ...current, serial_number: event.target.value }))} />
              </div>
              <div className="space-y-1.5">
                <Label>Asset tag</Label>
                <Input value={form.asset_tag} onChange={(event) => setForm((current) => ({ ...current, asset_tag: event.target.value }))} />
              </div>
            </section>

            <section className="grid gap-3 sm:grid-cols-2">
              <p className="text-[12px] font-semibold uppercase tracking-wide text-[#90A7C4] sm:col-span-2">3. Management address</p>
              <div className="space-y-1.5">
                <Label>Management IP</Label>
                <Input value={form.ip_address} onChange={(event) => setForm((current) => ({ ...current, ip_address: event.target.value }))} placeholder="192.168.1.1" />
              </div>
              <div className="space-y-1.5">
                <Label>Management port</Label>
                <Input value={form.port} onChange={(event) => setForm((current) => ({ ...current, port: event.target.value }))} placeholder={form.role === "firewall" ? "443" : "Optional"} />
              </div>
              <div className="space-y-1.5 sm:col-span-2">
                <Label>MAC address</Label>
                <Input value={form.mac_address} onChange={(event) => setForm((current) => ({ ...current, mac_address: event.target.value }))} placeholder="Optional" />
              </div>
            </section>

            <section className="space-y-3">
              <p className="text-[12px] font-semibold uppercase tracking-wide text-[#90A7C4]">4. Monitoring</p>
              <label className="flex items-center justify-between rounded-[10px] border border-[#D9E6F5] px-3 py-2.5">
                <span>
                  <span className="block text-[13px] font-medium text-[#102C55]">Read this device over SNMP</span>
                  <span className="block text-[12px] text-[#607DA5]">Ping always checks whether the device answers. SNMP is used for switches, routers, firewalls, and access points.</span>
                </span>
                <Switch checked={form.use_snmp} onCheckedChange={(checked) => setForm((current) => ({ ...current, use_snmp: checked }))} />
              </label>
              {form.use_snmp ? (
                <div className="grid gap-3 sm:grid-cols-2">
                  <div className="space-y-1.5">
                    <Label>SNMP version</Label>
                    <Select value={form.snmp_version} onValueChange={(value) => setForm((current) => ({ ...current, snmp_version: value as SnmpVersion }))}>
                      <SelectTrigger>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="v1">SNMPv1</SelectItem>
                        <SelectItem value="v2c">SNMPv2c</SelectItem>
                        <SelectItem value="v3">SNMPv3</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                  <div className="space-y-1.5">
                    <Label>SNMP port</Label>
                    <Input value={form.snmp_port} onChange={(event) => setForm((current) => ({ ...current, snmp_port: event.target.value }))} />
                  </div>
                  {form.snmp_version === "v3" ? (
                    <>
                      <div className="space-y-1.5">
                        <Label>SNMPv3 username</Label>
                        <Input value={form.username} onChange={(event) => setForm((current) => ({ ...current, username: event.target.value }))} />
                      </div>
                      <div className="space-y-1.5">
                        <Label>SNMPv3 password {editing ? "(leave blank to keep)" : ""}</Label>
                        <Input type="password" value={form.password} onChange={(event) => setForm((current) => ({ ...current, password: event.target.value }))} autoComplete="new-password" />
                      </div>
                    </>
                  ) : (
                    <div className="space-y-1.5 sm:col-span-2">
                      <Label>SNMP community {editing ? "(leave blank to keep)" : ""}</Label>
                      <Input value={form.snmp_community} onChange={(event) => setForm((current) => ({ ...current, snmp_community: event.target.value }))} placeholder={editing ? "Saved community stays unchanged" : "Community string"} />
                    </div>
                  )}
                </div>
              ) : null}
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <Label>Poll interval (seconds)</Label>
                  <Input value={form.poll_interval_sec} onChange={(event) => setForm((current) => ({ ...current, poll_interval_sec: event.target.value }))} />
                </div>
                <label className="flex items-center justify-between rounded-[10px] border border-[#D9E6F5] px-3 py-2.5">
                  <span className="text-[13px] font-medium text-[#102C55]">Active</span>
                  <Switch checked={form.is_active} onCheckedChange={(checked) => setForm((current) => ({ ...current, is_active: checked }))} />
                </label>
              </div>
              <div className="space-y-1.5">
                <Label>Notes</Label>
                <Textarea rows={3} value={form.notes} onChange={(event) => setForm((current) => ({ ...current, notes: event.target.value }))} placeholder="Uplink, VLAN, or anything the next engineer should know" />
              </div>
            </section>
          </div>

          <DialogFooter className="border-t border-[#E8F0FA] px-6 py-3">
            <button type="button" onClick={() => setDialogOpen(false)} className="h-9 rounded-lg border border-[#D9E6F5] px-3 text-[13px] font-medium text-[#102C55]">
              Cancel
            </button>
            <button
              type="button"
              onClick={() => void save()}
              disabled={saving}
              className="inline-flex h-9 items-center rounded-lg bg-[#0875E1] px-3 text-[13px] font-semibold text-white disabled:opacity-60"
            >
              {saving ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : null}
              {editing ? "Save changes" : "Add device"}
            </button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
