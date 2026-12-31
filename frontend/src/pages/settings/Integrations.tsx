import { Link } from "react-router-dom"
import { ArrowRight, CircleSlash, Cpu, DoorOpen, MapPin, Smartphone, Video, type LucideIcon } from "lucide-react"
import { LoadState, SettingsLayout, SettingsSection, StatusPill, type Tone } from "@/components/settings/settings-ui"
import { Button } from "@/components/ui/button"
import { getStoredUser } from "@/lib/auth"
import { isPathAllowedForRole } from "@/lib/role-access"
import { useSystemInfo, type ConnectionKey, type ConnectionState } from "@/lib/system-info-api"
import { MODULE_ON, ROUTES } from "@/routes/config"

const ITEMS: Record<ConnectionKey, { name: string; desc: string; icon: LucideIcon; href: string }> = {
  nvr: { name: "Cameras & NVRs", desc: "Live video and recordings", icon: Video, href: ROUTES.INFRASTRUCTURE_NVRS },
  ai: { name: "AI servers", desc: "Detection and face recognition", icon: Cpu, href: ROUTES.OPS_ML_SERVERS },
  cities: { name: "City servers", desc: "Records and images from other cities", icon: MapPin, href: ROUTES.LOCATIONS_SYNC },
  lane: {
    name: "Gates & face readers",
    desc: "Attendance and access control",
    icon: DoorOpen,
    href: ROUTES.INFRASTRUCTURE_LANE_DEVICES,
  },
  phones: { name: "Mobile app", desc: "Staff phones with the CIIS app", icon: Smartphone, href: ROUTES.MOBILE_ALERTS },
}

const STATE: Record<ConnectionState, { label: string; tone: Tone }> = {
  ok: { label: "Working", tone: "green" },
  partial: { label: "Partly working", tone: "amber" },
  problem: { label: "Not reachable", tone: "red" },
  idle: { label: "Not used today", tone: "gray" },
  none: { label: "Not set up", tone: "gray" },
}

const NOT_AVAILABLE = [
  ...(MODULE_ON.warehouse ? [{ name: "ERP (SAP / Oracle)", desc: "Inventory sync" }] : []),
  { name: "FBR / Customs portal", desc: "Clearance data" },
  { name: "Email (SMTP)", desc: "Notification emails" },
  { name: "SMS gateway", desc: "Text message alerts" },
]

export default function IntegrationsPage() {
  const { data, isLoading, error } = useSystemInfo()
  const user = getStoredUser()
  return (
    <SettingsLayout title="Integrations" description="Devices and servers connected to CIIS, with their real status.">
      <LoadState loading={isLoading} error={error} />
      {data && (
        <div className="space-y-6">
          <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
            {data.connections.map((c) => {
              const item = ITEMS[c.key]
              const state = STATE[c.state]
              const Icon = item.icon
              return (
                <div key={c.key} className="flex flex-col rounded-xl border bg-card p-5 shadow-sm">
                  <div className="flex items-start justify-between gap-3">
                    <span className="flex h-10 w-10 items-center justify-center rounded-lg bg-primary/10 text-primary">
                      <Icon className="h-5 w-5" />
                    </span>
                    <StatusPill tone={state.tone}>{state.label}</StatusPill>
                  </div>
                  <p className="mt-4 font-semibold">{item.name}</p>
                  <p className="text-sm text-muted-foreground">{item.desc}</p>
                  <p className="mt-3 text-sm">{c.summary}</p>
                  {isPathAllowedForRole(item.href, user?.role, user?.allowed_modules) && (
                    <div className="mt-auto pt-4">
                      <Button asChild variant="outline" size="sm">
                        <Link to={item.href}>
                          Open
                          <ArrowRight className="ml-1.5 h-4 w-4" />
                        </Link>
                      </Button>
                    </div>
                  )}
                </div>
              )
            })}
          </div>
          <SettingsSection
            icon={CircleSlash}
            title="Not available yet"
            description="CIIS has no connection to these systems. They need to be developed first."
          >
            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
              {NOT_AVAILABLE.map((n) => (
                <div key={n.name} className="rounded-lg border border-dashed p-3">
                  <p className="text-sm font-medium text-muted-foreground">{n.name}</p>
                  <p className="text-xs text-muted-foreground">{n.desc}</p>
                </div>
              ))}
            </div>
          </SettingsSection>
        </div>
      )}
    </SettingsLayout>
  )
}
