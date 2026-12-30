import { Link } from "react-router-dom"
import { Bell, Mail, MessageSquare, Smartphone, type LucideIcon } from "lucide-react"
import { LoadState, SettingsLayout, StatusPill, type Tone } from "@/components/settings/settings-ui"
import { Button } from "@/components/ui/button"
import { getStoredUser } from "@/lib/auth"
import { isPathAllowedForRole } from "@/lib/role-access"
import { useSystemInfo } from "@/lib/system-info-api"
import { ROUTES } from "@/routes/config"

type Channel = { name: string; desc: string; icon: LucideIcon; tone: Tone; status: string; note?: string; href?: string }

export default function NotificationsPage() {
  const { data, isLoading, error } = useSystemInfo()
  const user = getStoredUser()
  const phones = data?.connections.find((c) => c.key === "phones")
  const channels: Channel[] = [
    {
      name: "In the app",
      desc: "The bell at the top of every page shows new alerts.",
      icon: Bell,
      tone: "green",
      status: "On",
    },
    {
      name: "On staff phones",
      desc: "Alerts for users who are signed in on the CIIS mobile app.",
      icon: Smartphone,
      tone: phones && phones.state !== "none" ? "green" : "gray",
      status: phones && phones.state !== "none" ? "On" : "No phones yet",
      note: phones?.summary,
      href: ROUTES.MOBILE_ALERTS,
    },
    { name: "Email", desc: "CIIS cannot send emails yet.", icon: Mail, tone: "gray", status: "Not available" },
    { name: "SMS", desc: "CIIS cannot send text messages yet.", icon: MessageSquare, tone: "gray", status: "Not available" },
  ]
  return (
    <SettingsLayout title="Notifications" description="The ways CIIS can tell people about alerts and requests.">
      <LoadState loading={isLoading} error={error} />
      {data && (
        <div className="grid gap-4 md:grid-cols-2">
          {channels.map(({ name, desc, icon: Icon, tone, status, note, href }) => (
            <div key={name} className="flex gap-4 rounded-xl border bg-card p-5 shadow-sm">
              <span
                className={
                  tone === "green"
                    ? "flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary"
                    : "flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-muted text-muted-foreground"
                }
              >
                <Icon className="h-5 w-5" />
              </span>
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="font-semibold">{name}</p>
                  <StatusPill tone={tone}>{status}</StatusPill>
                </div>
                <p className="mt-1 text-sm text-muted-foreground">{desc}</p>
                {note && <p className="mt-2 text-sm">{note}</p>}
                {href && isPathAllowedForRole(href, user?.role, user?.allowed_modules) && (
                  <Button asChild variant="outline" size="sm" className="mt-3">
                    <Link to={href}>Open mobile alerts</Link>
                  </Button>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
    </SettingsLayout>
  )
}
