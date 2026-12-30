import { useCallback, useEffect, useMemo, useState } from "react"
import { Link } from "react-router-dom"
import {
  Activity,
  Camera,
  Cpu,
  DoorOpen,
  HardDrive,
  Loader2,
  Network,
  RefreshCw,
  Search,
  Server,
  Zap,
} from "lucide-react"
import {
  fetchInfraDevices,
  probeInfraDevice,
  refreshInfraMonitoring,
  type DeviceType,
  type InfraDevice,
  type NvrHddDisk,
  type NvrHealthScorecard,
} from "@/lib/infrastructure-api"
import { fetchLaneDevices, testLaneDevice, type LaneDevice } from "@/lib/lane-devices-api"
import { formatWhen } from "@/lib/format-datetime"
import { cn } from "@/lib/utils"
import {
  ROUTES,
  getInfrastructureCameraDetailPath,
  getInfrastructureLaneDevicePath,
  getInfrastructureNvrDetailPath,
  getInfrastructureServerDetailPath,
} from "@/routes/config"

type BoardKind = DeviceType | "lane"
type StatusFilter = "all" | "attention" | "offline"

type HealthRow = {
  key: string
  kind: BoardKind
  typeLabel: string
  name: string
  subtitle: string
  href: string | null
  ip: string
  protocol: string
  status: string
  statusLabel: string
  healthLabel: string
  healthLevel: string
  reading: string
  lastChecked: string | null
  error: string
  attention: boolean
  infraId?: number
  laneId?: number
}

const TYPE_FILTERS: { id: "all" | BoardKind; label: string }[] = [
  { id: "all", label: "All" },
  { id: "camera", label: "Cameras" },
  { id: "nvr", label: "NVRs" },
  { id: "server", label: "Servers" },
  { id: "network", label: "Network" },
  { id: "ups", label: "UPS" },
  { id: "inverter", label: "Inverters" },
  { id: "lane", label: "Lane" },
]

const KIND_ICON: Record<BoardKind, typeof Activity> = {
  camera: Camera,
  nvr: HardDrive,
  server: Server,
  network: Network,
  ups: Zap,
  inverter: Zap,
  lane: DoorOpen,
}

function metricNumber(metrics: Record<string, unknown>, key: string): number | null {
  const value = metrics[key]
  if (typeof value === "number" && Number.isFinite(value)) return value
  if (typeof value === "string" && value.trim() && Number.isFinite(Number(value))) return Number(value)
  return null
}

function metricText(metrics: Record<string, unknown>, key: string): string {
  const value = metrics[key]
  if (value == null || value === "") return ""
  return String(value)
}

function healthDot(level: string) {
  const value = level.toLowerCase()
  if (value === "healthy" || value === "ok" || value === "online" || value === "normal") return "bg-[#12A66A]"
  if (value === "warning" || value === "degraded") return "bg-[#FF9D2E]"
  if (value === "critical" || value === "error" || value === "offline" || value === "fault") return "bg-[#FF4D59]"
  return "bg-[#90A7C4]"
}

function statusTone(status: string) {
  if (status === "online") return "bg-[#E8F8F0] text-[#0E8A58]"
  if (status === "degraded" || status === "maintenance") return "bg-[#FFF4E5] text-[#C56A00]"
  if (status === "offline" || status === "fault") return "bg-[#FDECEE] text-[#D7263D]"
  return "bg-[#F2F5F8] text-[#607DA5]"
}

function deviceHref(device: InfraDevice): string | null {
  if (device.device_type === "camera") return getInfrastructureCameraDetailPath(device.id)
  if (device.device_type === "nvr") return getInfrastructureNvrDetailPath(device.id)
  if (device.device_type === "server") return getInfrastructureServerDetailPath(device.id)
  if (device.device_type === "network") return ROUTES.INFRASTRUCTURE_NETWORK
  if (device.device_type === "ups") return ROUTES.INFRASTRUCTURE_UPS
  if (device.device_type === "inverter") return ROUTES.INFRASTRUCTURE_INVERTERS
  return null
}

function cameraTitle(device: InfraDevice): { name: string; subtitle: string } {
  const meta = device.metadata || {}
  const code = String(meta.camera_code || device.asset_tag || "").trim()
  const channel = meta.channel
  const channelLabel = channel != null && channel !== "" ? `Channel ${channel}` : ""
  const name = code || device.name
  const subtitle = [device.name !== name ? device.name : "", channelLabel, device.site_name]
    .filter(Boolean)
    .join(" · ")
  return { name, subtitle }
}

function nvrReading(device: InfraDevice): { healthLabel: string; healthLevel: string; reading: string; attention: boolean } {
  const metrics = device.last_metrics || {}
  const health = metrics.health as NvrHealthScorecard | undefined
  const disks = Array.isArray(metrics.hdd_list) ? (metrics.hdd_list as NvrHddDisk[]) : []
  const diskBits = disks
    .slice(0, 4)
    .map((disk) => `HDD ${disk.disk_number} ${disk.usage_display || disk.status || ""}`.trim())
  const parts = [
    health?.cameras?.label,
    health?.recording?.label,
    health?.storage?.label,
    diskBits.join(" · "),
  ].filter(Boolean)
  const level = health?.overall || (device.status === "online" ? "healthy" : device.status)
  return {
    healthLabel: health?.overall_label || (device.status === "online" ? "Online" : device.status_label),
    healthLevel: level,
    reading: parts.join(" · ") || "Poll the NVR for storage and recording",
    attention: level === "critical" || level === "warning" || device.status !== "online",
  }
}

function cameraReading(device: InfraDevice): { healthLabel: string; healthLevel: string; reading: string; attention: boolean } {
  const metrics = device.last_metrics || {}
  const reachable = metrics.reachable
  const rtsp = metrics.rtsp_port_open
  const latency = metricText(metrics, "latency_check")
  const bits = [
    reachable === true ? "Reachable" : reachable === false ? "Unreachable" : "",
    rtsp === true ? "RTSP open" : rtsp === false ? "RTSP closed" : "",
    latency ? `Latency ${latency}` : "",
  ].filter(Boolean)
  if (device.status !== "online" || reachable === false) {
    return {
      healthLabel: device.status !== "online" ? device.status_label : "Unreachable",
      healthLevel: device.status !== "online" ? device.status : "offline",
      reading: bits.join(" · ") || device.last_error || "Camera is not online",
      attention: true,
    }
  }
  return {
    healthLabel: "Online",
    healthLevel: "healthy",
    reading: bits.join(" · ") || "Camera answered the last poll",
    attention: false,
  }
}

function serverReading(device: InfraDevice): { healthLabel: string; healthLevel: string; reading: string; attention: boolean } {
  const metrics = device.last_metrics || {}
  const cpu = metricNumber(metrics, "cpu_percent")
  const ram = metricNumber(metrics, "memory_percent")
  const disk = metricNumber(metrics, "disk_percent") ?? metricNumber(metrics, "storage_percent")
  const bits = [
    cpu != null ? `CPU ${cpu}%` : "",
    ram != null ? `RAM ${ram}%` : "",
    disk != null ? `Disk ${disk}%` : "",
  ].filter(Boolean)
  const high = (cpu != null && cpu >= 90) || (ram != null && ram >= 90) || (disk != null && disk >= 90)
  return {
    healthLabel: device.status === "online" ? (high ? "High load" : "Online") : device.status_label,
    healthLevel: device.status !== "online" ? device.status : high ? "warning" : "healthy",
    reading: bits.join(" · ") || "Poll the server for CPU, RAM, and disk",
    attention: device.status !== "online" || high,
  }
}

function powerReading(device: InfraDevice): { healthLabel: string; healthLevel: string; reading: string; attention: boolean } {
  const metrics = device.last_metrics || {}
  const battery = metricNumber(metrics, "battery_percent")
  const load = metricNumber(metrics, "load_kw")
  const solar = metricNumber(metrics, "solar_kw") ?? metricNumber(metrics, "pv_power_kw")
  const grid = metrics.grid_available
  const bits = [
    battery != null ? `Battery ${battery}%` : "",
    load != null ? `Load ${load} kW` : "",
    solar != null ? `Solar ${solar} kW` : "",
    grid == null ? "" : grid ? "Grid available" : "Grid unavailable",
  ].filter(Boolean)
  const lowBattery = battery != null && battery < 20
  const gridDown = grid === false
  return {
    healthLabel: device.status !== "online" ? device.status_label : lowBattery || gridDown ? "Attention" : "Online",
    healthLevel: device.status !== "online" ? device.status : lowBattery || gridDown ? "warning" : "healthy",
    reading: bits.join(" · ") || "Poll the unit for battery and load",
    attention: device.status !== "online" || lowBattery || gridDown,
  }
}

function networkReading(device: InfraDevice): { healthLabel: string; healthLevel: string; reading: string; attention: boolean } {
  const metrics = device.last_metrics || {}
  const reachable = metrics.reachable
  const latency = metricText(metrics, "latency_check")
  const bits = [
    device.network_role ? device.network_role : "",
    reachable === true ? "Reachable" : reachable === false ? "Unreachable" : "",
    latency ? `Latency ${latency}` : "",
  ].filter(Boolean)
  return {
    healthLabel: device.status === "online" ? "Online" : device.status_label,
    healthLevel: device.status === "online" ? "healthy" : device.status,
    reading: bits.join(" · ") || "Poll the appliance for reachability",
    attention: device.status !== "online",
  }
}

function infraRow(device: InfraDevice): HealthRow {
  const metrics = device.last_metrics || {}
  const reading =
    device.device_type === "nvr"
      ? nvrReading(device)
      : device.device_type === "camera"
        ? cameraReading(device)
        : device.device_type === "server"
          ? serverReading(device)
          : device.device_type === "ups" || device.device_type === "inverter"
            ? powerReading(device)
            : networkReading(device)
  const camera = device.device_type === "camera" ? cameraTitle(device) : null
  const viaNvr = device.device_type === "camera" && device.metadata?.nvr_id
  return {
    key: `infra-${device.id}`,
    kind: device.device_type,
    typeLabel: device.device_type_label,
    name: camera?.name || device.name,
    subtitle: camera?.subtitle || [device.model_number, device.site_name, device.install_location].filter(Boolean).join(" · "),
    href: deviceHref(device),
    ip: device.ip_address ? (viaNvr ? `Via NVR ${device.ip_address}` : device.ip_address) : "—",
    protocol: device.primary_protocol_label,
    status: device.status,
    statusLabel: device.status_label,
    healthLabel: reading.healthLabel,
    healthLevel: reading.healthLevel,
    reading: reading.reading,
    lastChecked: device.last_polled_at || device.last_seen_at,
    error: device.last_error || "",
    attention: reading.attention || Boolean(device.last_error),
    infraId: device.id,
  }
}

function laneRow(device: LaneDevice): HealthRow {
  const configured = Boolean(device.ip_address)
  const online = device.last_test_ok === true
  const failed = device.last_test_ok === false
  const status = !configured ? "unknown" : online ? "online" : failed ? "offline" : "unknown"
  const statusLabel = !configured ? "Not configured" : online ? "Online" : failed ? "No answer" : "Not tested"
  const reading = [
    device.attendance_label,
    device.last_test_message,
    device.last_face_sync_message,
  ]
    .filter(Boolean)
    .join(" · ")
  return {
    key: `lane-${device.id}`,
    kind: "lane",
    typeLabel: device.role_label,
    name: device.name,
    subtitle: device.device_summary || device.role_label,
    href: getInfrastructureLaneDevicePath(device.id),
    ip: device.ip_address || "—",
    protocol: device.port ? `Port ${device.port}` : "Lane device",
    status,
    statusLabel,
    healthLabel: statusLabel,
    healthLevel: status,
    reading: reading || (configured ? "Open the device and run a connection test" : "Add the IP address on Lane Devices"),
    lastChecked: device.last_test_at || device.last_face_sync_at || device.last_alarm_check_at,
    error: failed ? device.last_test_message : "",
    attention: !configured || failed,
    laneId: device.id,
  }
}

export default function DeviceHealthPage() {
  const [rows, setRows] = useState<HealthRow[]>([])
  const [loading, setLoading] = useState(true)
  const [polling, setPolling] = useState(false)
  const [probingKey, setProbingKey] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [typeFilter, setTypeFilter] = useState<"all" | BoardKind>("all")
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all")
  const [search, setSearch] = useState("")

  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true)
    setError(null)
    try {
      const [devices, lane] = await Promise.all([
        fetchInfraDevices(),
        fetchLaneDevices().catch(() => ({ devices: [] as LaneDevice[], alarms: [] })),
      ])
      const next = [
        ...devices.filter((device) => device.is_active !== false).map(infraRow),
        ...lane.devices.filter((device) => device.is_active !== false).map(laneRow),
      ]
      setRows(next)
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load device health")
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
    const id = window.setInterval(() => void load(true), 20000)
    return () => window.clearInterval(id)
  }, [load])

  const filtered = useMemo(() => {
    const query = search.trim().toLowerCase()
    return rows.filter((row) => {
      if (typeFilter !== "all" && row.kind !== typeFilter) return false
      if (statusFilter === "offline" && row.status !== "offline" && row.status !== "fault") return false
      if (statusFilter === "attention" && !row.attention) return false
      if (!query) return true
      return [row.name, row.subtitle, row.ip, row.typeLabel, row.reading, row.healthLabel]
        .join(" ")
        .toLowerCase()
        .includes(query)
    })
  }, [rows, search, statusFilter, typeFilter])

  const online = rows.filter((row) => row.status === "online").length
  const offline = rows.filter((row) => row.status === "offline" || row.status === "fault").length
  const attention = rows.filter((row) => row.attention).length

  const refreshAll = async () => {
    setPolling(true)
    try {
      await refreshInfraMonitoring()
      await load(true)
    } catch (err) {
      setError(err instanceof Error ? err.message : "Refresh failed")
    } finally {
      setPolling(false)
    }
  }

  const pollOne = async (row: HealthRow) => {
    setProbingKey(row.key)
    try {
      if (row.infraId != null) await probeInfraDevice(row.infraId)
      else if (row.laneId != null) await testLaneDevice(row.laneId)
      await load(true)
    } catch (err) {
      setError(err instanceof Error ? err.message : "Poll failed")
    } finally {
      setProbingKey(null)
    }
  }

  return (
    <div className="flex w-full min-w-0 max-w-full flex-col gap-4">
      <div className="flex flex-col gap-3 lg:flex-row lg:items-start lg:justify-between">
        <div className="flex min-w-0 items-start gap-2.5">
          <div className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-[#EAF3FC]">
            <Activity className="h-[18px] w-[18px] text-[#0875E1]" />
          </div>
          <div className="min-w-0">
            <p className="text-[11px] font-semibold uppercase tracking-wide text-[#90A7C4]">Infrastructure Monitoring</p>
            <h1 className="text-[22px] font-bold tracking-tight text-[#102C55]">Device health</h1>
            <p className="mt-0.5 text-[13px] text-[#607DA5]">
              Live health for cameras, NVRs, servers, network, power, and lane machines.
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={() => void refreshAll()}
          className="inline-flex h-9 items-center gap-1.5 rounded-lg border border-[#D9E6F5] bg-white px-3 text-[13px] font-medium text-[#102C55] hover:bg-[#F7FAFD]"
        >
          <RefreshCw className={cn("h-3.5 w-3.5", (loading || polling) && "animate-spin")} />
          Sync &amp; poll
        </button>
      </div>

      {error ? (
        <div className="rounded-[10px] border border-[#F5C2C7] bg-[#FDECEE] px-3 py-2 text-[13px] text-[#D7263D]">{error}</div>
      ) : null}

      <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
        {[
          ["Devices", rows.length],
          ["Online", online],
          ["Needs attention", attention],
          ["Offline", offline],
        ].map(([label, value]) => (
          <div key={String(label)} className="rounded-[10px] border border-[#D9E6F5] bg-white px-3.5 py-3 shadow-[0_1px_2px_rgba(16,44,85,0.04)]">
            <p className="text-[12px] font-medium text-[#607DA5]">{label}</p>
            <p className="mt-2 text-[26px] font-bold leading-none tracking-tight text-[#102C55]">{value}</p>
          </div>
        ))}
      </div>

      <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
        <div className="flex flex-wrap gap-2">
          {TYPE_FILTERS.map((item) => (
            <button
              key={item.id}
              type="button"
              onClick={() => setTypeFilter(item.id)}
              className={cn(
                "h-8 rounded-full border px-3 text-[12px] font-semibold",
                typeFilter === item.id ? "border-[#0875E1] bg-[#0875E1] text-white" : "border-[#D9E6F5] bg-white text-[#102C55]",
              )}
            >
              {item.label}
            </button>
          ))}
        </div>
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
          <div className="flex gap-2">
            {([
              ["all", "All status"],
              ["attention", "Attention"],
              ["offline", "Offline"],
            ] as const).map(([id, label]) => (
              <button
                key={id}
                type="button"
                onClick={() => setStatusFilter(id)}
                className={cn(
                  "h-8 rounded-full border px-3 text-[12px] font-semibold",
                  statusFilter === id ? "border-[#102C55] bg-[#102C55] text-white" : "border-[#D9E6F5] bg-white text-[#102C55]",
                )}
              >
                {label}
              </button>
            ))}
          </div>
          <label className="relative block w-full sm:w-[240px]">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[#607DA5]" />
            <input
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder="Search name, IP, channel"
              className="h-9 w-full rounded-lg border border-[#D9E6F5] bg-white pl-8 pr-3 text-[13px] text-[#102C55] outline-none placeholder:text-[#90A7C4] focus:border-[#0875E1]"
            />
          </label>
        </div>
      </div>

      <div className="overflow-hidden rounded-[12px] border border-[#D9E6F5] bg-white shadow-[0_1px_2px_rgba(16,44,85,0.04)]">
        {loading ? (
          <div className="flex justify-center py-16">
            <Loader2 className="h-5 w-5 animate-spin text-[#0875E1]" />
          </div>
        ) : filtered.length === 0 ? (
          <p className="px-4 py-12 text-center text-[13px] text-[#607DA5]">
            {rows.length === 0 ? "No devices are registered yet." : "No devices match this filter."}
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[980px] text-left">
              <thead>
                <tr className="border-b border-[#D9E6F5] bg-[#F7FAFD] text-[11px] font-semibold uppercase tracking-wide text-[#607DA5]">
                  <th className="px-4 py-3">Device</th>
                  <th className="px-3 py-3">Type</th>
                  <th className="px-3 py-3">Network</th>
                  <th className="px-3 py-3">Status</th>
                  <th className="px-3 py-3">Health</th>
                  <th className="px-3 py-3">Reading</th>
                  <th className="px-3 py-3">Last checked</th>
                  <th className="px-3 py-3" />
                </tr>
              </thead>
              <tbody>
                {filtered.map((row) => {
                  const Icon = KIND_ICON[row.kind] || Cpu
                  return (
                    <tr key={row.key} className="border-b border-[#EEF3F9] align-top last:border-0">
                      <td className="px-4 py-3">
                        <div className="flex items-start gap-2.5">
                          <div className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-[#EAF3FC]">
                            <Icon className="h-4 w-4 text-[#0875E1]" />
                          </div>
                          <div className="min-w-0">
                            {row.href ? (
                              <Link to={row.href} className="text-[13px] font-semibold text-[#102C55] hover:underline">
                                {row.name}
                              </Link>
                            ) : (
                              <p className="text-[13px] font-semibold text-[#102C55]">{row.name}</p>
                            )}
                            {row.subtitle ? <p className="mt-0.5 text-[12px] text-[#607DA5]">{row.subtitle}</p> : null}
                          </div>
                        </div>
                      </td>
                      <td className="px-3 py-3 text-[13px] text-[#102C55]">{row.typeLabel}</td>
                      <td className="px-3 py-3">
                        <p className="font-mono text-[12px] tabular-nums text-[#102C55]">{row.ip}</p>
                        <p className="text-[11px] text-[#607DA5]">{row.protocol}</p>
                      </td>
                      <td className="px-3 py-3">
                        <span className={cn("inline-flex rounded-full px-2 py-0.5 text-[11px] font-semibold", statusTone(row.status))}>
                          {row.statusLabel}
                        </span>
                        {row.error ? (
                          <p className="mt-1 max-w-[12rem] truncate text-[11px] text-[#C56A00]" title={row.error}>
                            {row.error}
                          </p>
                        ) : null}
                      </td>
                      <td className="px-3 py-3">
                        <div className="inline-flex items-center gap-1.5 text-[13px] font-medium text-[#102C55]">
                          <span className={cn("inline-block h-2 w-2 rounded-full", healthDot(row.healthLevel))} />
                          {row.healthLabel}
                        </div>
                      </td>
                      <td className="max-w-[22rem] px-3 py-3 text-[12px] text-[#607DA5]">{row.reading}</td>
                      <td className="whitespace-nowrap px-3 py-3 text-[12px] text-[#607DA5]">{formatWhen(row.lastChecked)}</td>
                      <td className="px-3 py-3">
                        {row.infraId != null || row.laneId != null ? (
                          <button
                            type="button"
                            onClick={() => void pollOne(row)}
                            className="inline-flex h-8 items-center rounded-lg border border-[#D9E6F5] px-2.5 text-[12px] font-medium text-[#102C55] hover:bg-[#F7FAFD]"
                          >
                            {probingKey === row.key ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : row.laneId != null ? "Test" : "Poll"}
                          </button>
                        ) : null}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  )
}
