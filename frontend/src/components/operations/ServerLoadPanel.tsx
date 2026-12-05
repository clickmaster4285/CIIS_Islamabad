import { useState } from "react"
import { AlertTriangle, CheckCircle2, Flame, WifiOff } from "lucide-react"
import type { LoadLevel, ServerLoad, ServerLoadSnapshot } from "@/lib/ops-central-api"
import { cn } from "@/lib/utils"

/** One sample of the two trend lines kept in the browser (newest last). */
export type LoadSample = { t: number; gpu: number | null; cpu: number | null }

/** Meter colours by state: fill + a lighter step of the same hue for the track. */
const LEVEL_STYLE: Record<LoadLevel, { fill: string; track: string; text: string; label: string }> = {
  ok: { fill: "bg-sky-600", track: "bg-sky-100", text: "text-foreground", label: "Normal" },
  warning: { fill: "bg-amber-500", track: "bg-amber-100", text: "text-amber-800", label: "High" },
  critical: { fill: "bg-red-600", track: "bg-red-100", text: "text-red-700", label: "At limit" },
  unknown: { fill: "bg-slate-300", track: "bg-slate-100", text: "text-muted-foreground", label: "No data" },
}

function fmtGb(mb: number | null | undefined): string {
  if (mb == null) return "—"
  return `${(mb / 1024).toFixed(1)} GB`
}

function pct(v: number | null | undefined): string {
  return v == null ? "—" : `${Math.round(v)}%`
}

function Meter({
  name,
  value,
  level,
  limit,
  detail,
}: {
  name: string
  value: number | null | undefined
  level: LoadLevel
  limit?: number
  detail?: string
}) {
  const style = LEVEL_STYLE[level] ?? LEVEL_STYLE.unknown
  const width = value == null ? 0 : Math.max(0, Math.min(100, value))
  return (
    <div className="grid grid-cols-[4.75rem_1fr_auto] items-center gap-x-2 gap-y-0.5">
      <span className="text-xs text-muted-foreground">{name}</span>
      <div
        className={cn("relative h-2 overflow-hidden rounded-full", style.track)}
        role="meter"
        aria-label={name}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={value ?? undefined}
        aria-valuetext={value == null ? "No data" : `${Math.round(value)}% · ${style.label}`}
        title={`${name}: ${pct(value)}${detail ? ` (${detail})` : ""}${limit ? ` · limit ${limit}%` : ""}`}
      >
        <div className={cn("h-full rounded-full transition-[width] duration-500", style.fill)} style={{ width: `${width}%` }} />
        {limit ? (
          <div className="absolute inset-y-0 w-px bg-foreground/40" style={{ left: `${limit}%` }} aria-hidden />
        ) : null}
      </div>
      <span className={cn("w-11 text-right text-xs font-semibold tabular-nums", style.text)}>{pct(value)}</span>
      {detail ? <span className="col-start-2 col-span-2 text-[10px] leading-tight text-muted-foreground">{detail}</span> : null}
    </div>
  )
}

/** Single-series trend (0–100%) with the guard limit as a dashed reference line and a hover readout. */
function TrendChart({
  title,
  samples,
  pick,
  limit,
}: {
  title: string
  samples: LoadSample[]
  pick: (s: LoadSample) => number | null
  limit?: number
}) {
  const [hover, setHover] = useState<number | null>(null)
  const W = 200
  const H = 44
  const n = samples.length
  const x = (i: number) => (n <= 1 ? W : (i / (n - 1)) * W)
  const y = (v: number) => H - (Math.max(0, Math.min(100, v)) / 100) * H

  // Break the line at gaps (server unreachable) instead of drawing through them.
  let d = ""
  let pen = false
  samples.forEach((s, i) => {
    const v = pick(s)
    if (v == null) {
      pen = false
      return
    }
    d += `${pen ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)} `
    pen = true
  })

  const hi = hover != null ? samples[hover] : null
  const hv = hi ? pick(hi) : null
  const last = n ? pick(samples[n - 1]) : null

  return (
    <div className="min-w-0">
      <div className="mb-0.5 flex items-baseline justify-between gap-2 text-[11px]">
        <span className="text-muted-foreground">{title}</span>
        <span className="tabular-nums text-foreground">
          {hi
            ? `${pct(hv)} · ${new Date(hi.t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })}`
            : `now ${pct(last)}`}
        </span>
      </div>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        preserveAspectRatio="none"
        className="h-11 w-full overflow-visible rounded-sm bg-muted/40"
        role="img"
        aria-label={`${title}, last ${n} readings, latest ${pct(last)}`}
        onMouseLeave={() => setHover(null)}
        onMouseMove={(e) => {
          if (n === 0) return
          const r = e.currentTarget.getBoundingClientRect()
          const i = Math.round(((e.clientX - r.left) / r.width) * (n - 1))
          setHover(Math.max(0, Math.min(n - 1, i)))
        }}
      >
        {limit ? (
          <line
            x1={0}
            x2={W}
            y1={y(limit)}
            y2={y(limit)}
            className="stroke-red-400"
            strokeWidth={1}
            strokeDasharray="3 3"
            vectorEffect="non-scaling-stroke"
          />
        ) : null}
        {d ? (
          <path d={d} fill="none" className="stroke-sky-600" strokeWidth={2} strokeLinejoin="round" vectorEffect="non-scaling-stroke" />
        ) : null}
        {hover != null ? (
          <line x1={x(hover)} x2={x(hover)} y1={0} y2={H} className="stroke-foreground/30" strokeWidth={1} vectorEffect="non-scaling-stroke" />
        ) : null}
        {hover != null && hv != null ? (
          <circle cx={x(hover)} cy={y(hv)} r={3} className="fill-sky-600 stroke-background" strokeWidth={2} vectorEffect="non-scaling-stroke" />
        ) : null}
      </svg>
    </div>
  )
}

const STATUS_BADGE: Record<ServerLoad["status"], { cls: string; Icon: typeof CheckCircle2; label: string }> = {
  ok: { cls: "border-emerald-300 bg-emerald-50 text-emerald-700", Icon: CheckCircle2, label: "Load normal" },
  busy: { cls: "border-amber-300 bg-amber-50 text-amber-800", Icon: AlertTriangle, label: "Load high" },
  overloaded: { cls: "border-red-300 bg-red-50 text-red-700", Icon: Flame, label: "Overloaded" },
  unreachable: { cls: "border-slate-300 bg-slate-50 text-slate-600", Icon: WifiOff, label: "No metrics" },
}

export function ServerLoadPanel({
  load,
  limits,
  history,
}: {
  load: ServerLoad | undefined
  limits: ServerLoadSnapshot["limits"] | undefined
  history: LoadSample[]
}) {
  if (!load) {
    return <p className="rounded-md border border-dashed px-3 py-2 text-xs text-muted-foreground">Reading live load…</p>
  }
  const badge = STATUS_BADGE[load.status] ?? STATUS_BADGE.unreachable
  const lv = load.levels
  const cams = load.cameras

  return (
    <div className="space-y-2.5 rounded-lg border bg-muted/20 p-3">
      <div className="flex items-center justify-between gap-2">
        <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Live load</p>
        <span className={cn("inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[11px] font-medium", badge.cls)}>
          <badge.Icon className="h-3 w-3" aria-hidden />
          {badge.label}
        </span>
      </div>

      {!load.reachable ? (
        <p className="text-xs text-muted-foreground">
          The ML service is not answering, so GPU and CPU load cannot be read.
        </p>
      ) : (
        <>
          <div className="space-y-1.5">
            <Meter
              name="GPU busy"
              value={load.gpu?.util_pct}
              level={lv?.gpu_util ?? "unknown"}
              limit={limits?.gpu_util_pct}
              detail={load.gpu?.decoder_util_pct != null ? `Video decoder ${pct(load.gpu.decoder_util_pct)}` : undefined}
            />
            <Meter
              name="GPU memory"
              value={load.gpu?.mem_pct}
              level={lv?.gpu_mem ?? "unknown"}
              limit={limits?.gpu_mem_pct}
              detail={
                load.gpu?.ml_mem_mb != null && load.gpu?.other_mem_mb != null
                  ? `${fmtGb(load.gpu?.mem_used_mb)} of ${fmtGb(load.gpu?.mem_total_mb)} · ML ${fmtGb(load.gpu.ml_mem_mb)} · other programs ${fmtGb(load.gpu.other_mem_mb)}`
                  : `${fmtGb(load.gpu?.mem_used_mb)} of ${fmtGb(load.gpu?.mem_total_mb)}`
              }
            />
            <Meter
              name="CPU"
              value={load.cpu?.cpu_pct}
              level={lv?.cpu ?? "unknown"}
              detail={
                load.cpu?.cpu_count
                  ? `${load.cpu.cpu_count} cores · ML process ${pct(load.cpu.process_cpu_machine_pct)} (${fmtGb(load.cpu.process_rss_mb)})`
                  : undefined
              }
            />
            <Meter
              name="RAM"
              value={load.ram?.pct}
              level={lv?.ram ?? "unknown"}
              limit={limits?.ram_pct}
              detail={`${fmtGb(load.ram?.used_mb)} of ${fmtGb(load.ram?.total_mb)}`}
            />
          </div>

          <div className="grid grid-cols-2 gap-3">
            <TrendChart title="GPU busy" samples={history} pick={(s) => s.gpu} limit={limits?.gpu_util_pct} />
            <TrendChart title="CPU" samples={history} pick={(s) => s.cpu} />
          </div>

          {cams ? (
            <p className="text-[11px] text-muted-foreground">
              Cameras streaming <span className="font-medium text-foreground tabular-nums">{cams.connected ?? 0}</span>
              {" · "}starved of detections{" "}
              <span className={cn("font-medium tabular-nums", (cams.starved ?? 0) > 0 ? "text-red-700" : "text-foreground")}>
                {cams.starved ?? 0}
              </span>
              {" · "}
              <span className="tabular-nums">{cams.total_infer_fps ?? 0}</span> detections/s
            </p>
          ) : null}
        </>
      )}

      {load.foreign_memory ? (
        <p className="rounded-md bg-amber-50 px-2 py-1.5 text-[11px] leading-snug text-amber-800">{load.foreign_memory}</p>
      ) : null}
      {load.overload_reasons && load.overload_reasons.length > 0 ? (
        <p className="rounded-md bg-red-50 px-2 py-1.5 text-[11px] leading-snug text-red-700">
          {load.overload_reasons.join(" · ")}. The GPU load guard removes un-pinned cameras if this lasts about a minute.
        </p>
      ) : null}
      {load.pinned_count || load.offloaded_count ? (
        <p className="text-[11px] text-muted-foreground">
          {load.pinned_count} pinned
          {load.offloaded_count ? (
            <>
              {" · "}
              <span className="font-medium text-red-700">{load.offloaded_count} removed for load (detections stopped)</span>
            </>
          ) : null}
        </p>
      ) : null}
    </div>
  )
}
