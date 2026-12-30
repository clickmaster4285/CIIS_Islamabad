import { useCallback, useEffect, useMemo, useState } from "react"
import { Link } from "react-router-dom"
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  Camera,
  CheckCircle2,
  Cpu,
  DoorOpen,
  Loader2,
  MapPin,
  Monitor,
  Phone,
  RefreshCw,
  Server,
  Shield,
  Unplug,
  Zap,
} from "lucide-react"
import {
  fetchHealthDashboard,
  type HealthDashboard,
  type HealthMetric,
  type HealthPanel,
  type HealthPanelStatus,
} from "@/lib/infrastructure-api"
import { cn } from "@/lib/utils"

const PANEL_ICONS: Record<string, typeof Activity> = {
  network: Shield,
  surveillance: Camera,
  servers: Server,
  access: DoorOpen,
  endpoints: Monitor,
  telephony: Phone,
  power: Zap,
  building: Activity,
  geofence: MapPin,
  service: Cpu,
}

const STATUS_LABEL: Record<HealthPanelStatus, string> = {
  healthy: "Healthy",
  warning: "Warning",
  down: "Down",
  not_connected: "Not connected",
}

const STATUS_DOT: Record<HealthPanelStatus, string> = {
  healthy: "bg-[#12A66A]",
  warning: "bg-[#FF9D2E]",
  down: "bg-[#FF4D59]",
  not_connected: "bg-[#90A7C4]",
}

const STATUS_PILL: Record<HealthPanelStatus, string> = {
  healthy: "bg-[#E8F8F0] text-[#0E8A58]",
  warning: "bg-[#FFF4E5] text-[#C56A00]",
  down: "bg-[#FDECEE] text-[#D7263D]",
  not_connected: "bg-[#F2F5F8] text-[#607DA5]",
}

const STATUS_BAR: Record<HealthPanelStatus, string> = {
  healthy: "bg-[#12A66A]",
  warning: "bg-[#FF9D2E]",
  down: "bg-[#FF4D59]",
  not_connected: "bg-[#C5D4E6]",
}

const METRIC_DOT: Record<HealthMetric["state"], string> = {
  ok: "bg-[#12A66A]",
  warning: "bg-[#FF9D2E]",
  down: "bg-[#FF4D59]",
  not_connected: "bg-[#C5D4E6]",
}

type Filter = "all" | "attention" | "not_connected"

function readingPercent(value: string): number | null {
  const ratio = value.match(/(\d+(?:\.\d+)?)\s*\/\s*(\d+(?:\.\d+)?)/)
  if (ratio) {
    const total = Number(ratio[2])
    if (!total) return null
    return Math.max(0, Math.min(100, Math.round((Number(ratio[1]) / total) * 100)))
  }
  const percent = value.match(/(\d+(?:\.\d+)?)%/)
  if (!percent) return null
  return Math.max(0, Math.min(100, Math.round(Number(percent[1]))))
}

function primaryMetric(panel: HealthPanel): HealthMetric | null {
  return panel.metrics.find((metric) => metric.state !== "not_connected") || panel.metrics[0] || null
}

function PanelCard({ panel }: { panel: HealthPanel }) {
  const Icon = PANEL_ICONS[panel.id] || Activity
  const [showWaiting, setShowWaiting] = useState(false)
  const primary = primaryMetric(panel)
  const live = panel.metrics.filter((metric) => metric.state !== "not_connected" && metric !== primary)
  const waiting = panel.metrics.filter((metric) => metric.state === "not_connected" && metric !== primary)
  const percent = primary && primary.state !== "not_connected" ? readingPercent(primary.value) : null
  const quiet = panel.status === "not_connected"

  return (
    <article
      id={`panel-${panel.id}`}
      className={cn(
        "flex h-full flex-col overflow-hidden rounded-[12px] border bg-white shadow-[0_1px_2px_rgba(16,44,85,0.04)]",
        quiet ? "border-dashed border-[#D5E2F0]" : "border-[#D9E6F5]",
      )}
    >
      <div className={cn("h-1", STATUS_BAR[panel.status])} />
      <div className="flex flex-1 flex-col p-4">
        <div className="flex items-start justify-between gap-3">
          <div className="flex min-w-0 items-start gap-3">
            <span
              className={cn(
                "flex h-10 w-10 shrink-0 items-center justify-center rounded-lg",
                quiet ? "bg-[#F4F7FB] text-[#90A7C4]" : "bg-[#F2F7FC] text-[#0875E1]",
              )}
            >
              <Icon className="h-[18px] w-[18px]" />
            </span>
            <div className="min-w-0">
              <p className="text-[11px] font-semibold uppercase tracking-wide text-[#90A7C4]">
                Panel {String(panel.sr).padStart(2, "0")}
              </p>
              <h2 className="text-[15px] font-semibold leading-snug text-[#102C55]">{panel.title}</h2>
            </div>
          </div>
          <span className={cn("inline-flex shrink-0 items-center gap-1.5 rounded-full px-2.5 py-1 text-[11px] font-semibold", STATUS_PILL[panel.status])}>
            <span className={cn("h-1.5 w-1.5 rounded-full", STATUS_DOT[panel.status])} />
            {STATUS_LABEL[panel.status]}
          </span>
        </div>

        {primary ? (
          <div className="mt-4 rounded-lg bg-[#F7FAFD] px-3 py-3">
            <p className="text-[11px] font-medium text-[#607DA5]">{primary.label}</p>
            <p className="mt-1 text-[18px] font-semibold leading-snug text-[#102C55]">
              {primary.state === "not_connected" ? primary.note || primary.value : primary.value}
            </p>
            {percent != null ? (
              <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-[#E4EEF8]">
                <div
                  className={cn("h-full rounded-full", STATUS_BAR[panel.status === "healthy" ? "healthy" : panel.status])}
                  style={{ width: `${percent}%` }}
                />
              </div>
            ) : null}
          </div>
        ) : (
          <p className="mt-4 text-[13px] text-[#607DA5]">{panel.summary}</p>
        )}

        {live.length > 0 ? (
          <ul className="mt-3 space-y-2.5">
            {live.map((metric) => (
              <li key={metric.label} className="rounded-lg border border-[#E8F0FA] px-3 py-2">
                <p className="flex items-center gap-2 text-[11px] font-medium text-[#607DA5]">
                  <span className={cn("h-1.5 w-1.5 shrink-0 rounded-full", METRIC_DOT[metric.state])} />
                  {metric.label}
                </p>
                <p className="mt-0.5 text-[13px] font-semibold leading-snug text-[#102C55]">{metric.value}</p>
              </li>
            ))}
          </ul>
        ) : null}

        {waiting.length > 0 ? (
          <div className="mt-3 border-t border-[#E8F0FA] pt-3">
            <button
              type="button"
              onClick={() => setShowWaiting((open) => !open)}
              className="text-[12px] font-semibold text-[#607DA5] hover:text-[#102C55]"
            >
              {showWaiting ? "Hide" : "Show"} {waiting.length} check{waiting.length === 1 ? "" : "s"} not connected yet
            </button>
            {showWaiting ? (
              <ul className="mt-2 space-y-1.5">
                {waiting.map((metric) => (
                  <li key={metric.label} className="text-[12px] leading-snug text-[#90A7C4]">
                    <span className="font-medium text-[#607DA5]">{metric.label}</span>
                    {metric.note || metric.value !== "Not connected" ? ` · ${metric.note || metric.value}` : ""}
                  </li>
                ))}
              </ul>
            ) : null}
          </div>
        ) : null}

        <div className="mt-auto pt-4">
          <Link
            to={panel.href}
            className="inline-flex items-center gap-1 text-[12px] font-semibold text-[#0875E1] hover:underline"
          >
            Open details
            <ArrowRight className="h-3.5 w-3.5" />
          </Link>
        </div>
      </div>
    </article>
  )
}

export default function HealthDashboardPage() {
  const [data, setData] = useState<HealthDashboard | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [filter, setFilter] = useState<Filter>("all")

  const load = useCallback(async (manual = false) => {
    if (manual) setRefreshing(true)
    setError(null)
    try {
      setData(await fetchHealthDashboard())
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load the health dashboard")
    } finally {
      setLoading(false)
      setRefreshing(false)
    }
  }, [])

  useEffect(() => {
    void load()
    const id = window.setInterval(() => void load(), 20000)
    return () => window.clearInterval(id)
  }, [load])

  const counts = data?.counts
  const panels = data?.panels || []
  const attention = panels.filter((panel) => panel.status === "down" || panel.status === "warning")
  const visible = useMemo(() => {
    if (filter === "attention") return panels.filter((panel) => panel.status === "down" || panel.status === "warning")
    if (filter === "not_connected") return panels.filter((panel) => panel.status === "not_connected")
    return panels
  }, [filter, panels])

  const overall: HealthPanelStatus =
    (counts?.down || 0) > 0 ? "down" : (counts?.warning || 0) > 0 ? "warning" : (counts?.healthy || 0) > 0 ? "healthy" : "not_connected"

  return (
    <div className="flex w-full min-w-0 max-w-full flex-col gap-4">
      <div className="flex flex-col gap-3 lg:flex-row lg:items-start lg:justify-between">
        <div className="flex min-w-0 items-start gap-2.5">
          <div className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-[#EAF3FC]">
            <Activity className="h-[18px] w-[18px] text-[#0875E1]" />
          </div>
          <div className="min-w-0">
            <p className="text-[11px] font-semibold uppercase tracking-wide text-[#90A7C4]">Central Ops · Annex-A</p>
            <h1 className="text-[22px] font-bold tracking-tight text-[#102C55]">Integrated health-monitoring dashboard</h1>
            <p className="mt-0.5 text-[13px] text-[#607DA5]">
              Live health of the facility systems. Open a panel for the full device page.
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          {data?.generated_at ? (
            <p className="hidden text-[12px] text-[#607DA5] sm:block">
              Updated {new Date(data.generated_at).toLocaleTimeString()}
            </p>
          ) : null}
          <button
            type="button"
            onClick={() => void load(true)}
            disabled={refreshing || loading}
            className="inline-flex h-9 items-center gap-1.5 rounded-lg border border-[#D9E6F5] bg-white px-3 text-[13px] font-medium text-[#102C55] hover:bg-[#F7FAFD] disabled:opacity-60"
          >
            {refreshing || (loading && !data) ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
            Refresh
          </button>
        </div>
      </div>

      {error ? (
        <div className="rounded-[10px] border border-[#F5C2C7] bg-[#FDECEE] px-3 py-2 text-[13px] text-[#D7263D]">{error}</div>
      ) : null}

      <div className={cn("rounded-[12px] border bg-white px-4 py-3 shadow-[0_1px_2px_rgba(16,44,85,0.04)]", overall === "down" ? "border-[#F5C2C7]" : overall === "warning" ? "border-[#F6D7A8]" : "border-[#D9E6F5]")}>
        <div className="flex flex-col gap-3">
          <div className="flex items-start gap-3">
            <span className={cn("mt-1 h-2.5 w-2.5 shrink-0 rounded-full", STATUS_DOT[overall])} />
            <div>
              <p className="text-[13px] font-semibold text-[#102C55]">
                {overall === "down"
                  ? "Attention needed"
                  : overall === "warning"
                    ? "Some systems need a check"
                    : overall === "healthy"
                      ? "Connected systems are healthy"
                      : "Waiting for the first readings"}
              </p>
              <p className="mt-0.5 text-[12px] text-[#607DA5]">
                {attention.length
                  ? attention.map((panel) => panel.title).join(" · ")
                  : "No warning or down panel on the connected checks."}
              </p>
            </div>
          </div>
          <div className="flex flex-wrap gap-2">
            {attention.map((panel) => (
              <a
                key={panel.id}
                href={`#panel-${panel.id}`}
                className={cn("rounded-full px-2.5 py-1 text-[11px] font-semibold", STATUS_PILL[panel.status])}
              >
                {panel.title.replace(", expiries and capacity", "")}
              </a>
            ))}
          </div>
        </div>
      </div>

      <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
        {(
          [
            ["healthy", "Healthy", CheckCircle2, "text-[#12A66A]", "bg-[#E8F8F0]"],
            ["warning", "Warning", AlertTriangle, "text-[#C56A00]", "bg-[#FFF4E5]"],
            ["down", "Down", AlertTriangle, "text-[#D7263D]", "bg-[#FDECEE]"],
            ["not_connected", "Not connected", Unplug, "text-[#607DA5]", "bg-[#F2F5F8]"],
          ] as const
        ).map(([key, label, Icon, iconClass, iconBg]) => (
          <div
            key={key}
            className="rounded-[10px] border border-[#D9E6F5] bg-white px-3.5 py-3 shadow-[0_1px_2px_rgba(16,44,85,0.04)]"
          >
            <div className="flex items-start justify-between gap-2">
              <p className="text-[12px] font-medium text-[#607DA5]">{label}</p>
              <span className={cn("flex h-8 w-8 items-center justify-center rounded-lg", iconBg)}>
                <Icon className={cn("h-4 w-4", iconClass)} />
              </span>
            </div>
            <p className="mt-2 text-[26px] font-bold leading-none tracking-tight text-[#102C55]">
              {counts ? counts[key] : "—"}
            </p>
          </div>
        ))}
      </div>

      <div className="flex flex-wrap items-center gap-2">
        {(
          [
            ["all", `All panels (${panels.length || 10})`],
            ["attention", `Needs attention (${attention.length})`],
            ["not_connected", `Not connected (${counts?.not_connected ?? 0})`],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            type="button"
            onClick={() => setFilter(key)}
            className={cn(
              "h-8 rounded-full border px-3 text-[12px] font-semibold",
              filter === key
                ? "border-[#0875E1] bg-[#0875E1] text-white"
                : "border-[#D9E6F5] bg-white text-[#102C55] hover:bg-[#F7FAFD]",
            )}
          >
            {label}
          </button>
        ))}
      </div>

      {loading && !data ? (
        <div className="grid gap-4 lg:grid-cols-2">
          {Array.from({ length: 4 }).map((_, index) => (
            <div key={index} className="h-64 animate-pulse rounded-[12px] border border-[#D9E6F5] bg-white" />
          ))}
        </div>
      ) : visible.length === 0 ? (
        <div className="rounded-[12px] border border-[#D9E6F5] bg-white px-4 py-10 text-center text-[13px] text-[#607DA5]">
          No panel matches this filter.
        </div>
      ) : (
        <div className="grid gap-4 lg:grid-cols-2">
          {visible.map((panel) => (
            <PanelCard key={panel.id} panel={panel} />
          ))}
        </div>
      )}
    </div>
  )
}
