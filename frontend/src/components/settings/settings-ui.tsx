import type { ReactNode } from "react"
import { NavLink } from "react-router-dom"
import { FileText, List, Loader2, MapPin, Plug, Settings, ShieldCheck, Bell, Users, type LucideIcon } from "lucide-react"
import { ModulePageLayout } from "@/components/dashboard/module-page-layout"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { getStoredUser } from "@/lib/auth"
import { isPathAllowedForRole } from "@/lib/role-access"
import { cn } from "@/lib/utils"
import { ROUTES } from "@/routes/config"

const TABS: { label: string; href: string; icon: LucideIcon }[] = [
  { label: "General", href: ROUTES.GENERAL_SETTINGS, icon: Settings },
  { label: "Users & Roles", href: ROUTES.USER_ROLE_MANAGEMENT, icon: Users },
  { label: "Lists & Options", href: ROUTES.LISTS_OPTIONS, icon: List },
  { label: "Locations & Sync", href: ROUTES.LOCATIONS_SYNC, icon: MapPin },
  { label: "Integrations", href: ROUTES.INTEGRATIONS, icon: Plug },
  { label: "Notifications", href: ROUTES.NOTIFICATIONS, icon: Bell },
  { label: "Security", href: ROUTES.SECURITY_ACCESS, icon: ShieldCheck },
  { label: "Logs", href: ROUTES.LOGS, icon: FileText },
]

/** Page frame of the System Configuration module: title plus tabs to its other pages. */
export function SettingsLayout({
  title,
  description,
  actions,
  children,
}: {
  title: string
  description: string
  actions?: ReactNode
  children: ReactNode
}) {
  const user = getStoredUser()
  const tabs = TABS.filter((t) => isPathAllowedForRole(t.href, user?.role, user?.allowed_modules))
  return (
    <ModulePageLayout
      title={title}
      description={description}
      breadcrumbs={[{ label: "System Configuration" }, { label: title }]}
      actions={actions}
    >
      {tabs.length > 1 && (
        <nav aria-label="System Configuration" className="mb-6 overflow-x-auto border-b">
          <div className="flex min-w-max gap-1">
            {tabs.map(({ label, href, icon: Icon }) => (
              <NavLink
                key={href}
                to={href}
                className={({ isActive }) =>
                  cn(
                    "-mb-px flex items-center gap-2 border-b-2 px-3 py-2.5 text-sm font-medium transition-colors",
                    isActive
                      ? "border-primary text-primary"
                      : "border-transparent text-muted-foreground hover:border-border hover:text-foreground"
                  )
                }
              >
                <Icon className="h-4 w-4" />
                {label}
              </NavLink>
            ))}
          </div>
        </nav>
      )}
      {children}
    </ModulePageLayout>
  )
}

export type Tone = "green" | "amber" | "red" | "blue" | "gray"

const PILL: Record<Tone, string> = {
  green: "bg-emerald-50 text-emerald-700 ring-emerald-600/20 dark:bg-emerald-950 dark:text-emerald-300",
  amber: "bg-amber-50 text-amber-800 ring-amber-600/20 dark:bg-amber-950 dark:text-amber-300",
  red: "bg-red-50 text-red-700 ring-red-600/20 dark:bg-red-950 dark:text-red-300",
  blue: "bg-blue-50 text-blue-700 ring-blue-600/20 dark:bg-blue-950 dark:text-blue-300",
  gray: "bg-muted text-muted-foreground ring-border",
}
const DOT: Record<Tone, string> = {
  green: "bg-emerald-500",
  amber: "bg-amber-500",
  red: "bg-red-500",
  blue: "bg-blue-500",
  gray: "bg-muted-foreground/50",
}

export function StatusPill({ tone, children }: { tone: Tone; children: ReactNode }) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-0.5 text-xs font-medium ring-1 ring-inset",
        PILL[tone]
      )}
    >
      <span className={cn("h-1.5 w-1.5 rounded-full", DOT[tone])} />
      {children}
    </span>
  )
}

export function StatTile({
  icon: Icon,
  label,
  value,
  hint,
  tone = "blue",
}: {
  icon: LucideIcon
  label: string
  value: ReactNode
  hint?: string
  tone?: Tone
}) {
  return (
    <div className="flex items-center gap-3 rounded-xl border bg-card p-4 shadow-sm">
      <span className={cn("flex h-10 w-10 shrink-0 items-center justify-center rounded-lg ring-1 ring-inset", PILL[tone])}>
        <Icon className="h-5 w-5" />
      </span>
      <div className="min-w-0">
        <p className="text-xs text-muted-foreground">{label}</p>
        <p className="truncate text-lg font-semibold leading-tight">{value}</p>
        {hint && <p className="truncate text-xs text-muted-foreground">{hint}</p>}
      </div>
    </div>
  )
}

export function SettingsSection({
  icon: Icon,
  title,
  description,
  children,
  className,
}: {
  icon: LucideIcon
  title: string
  description?: string
  children: ReactNode
  className?: string
}) {
  return (
    <Card className={className}>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <Icon className="h-5 w-5 text-primary" />
          {title}
        </CardTitle>
        {description && <CardDescription>{description}</CardDescription>}
      </CardHeader>
      <CardContent>{children}</CardContent>
    </Card>
  )
}

/** One fact per line: what it is on the left, its value on the right. */
export function InfoRow({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return (
    <div className="flex items-center justify-between gap-4 border-b py-3 first:pt-0 last:border-0 last:pb-0">
      <div className="min-w-0">
        <p className="text-sm font-medium">{label}</p>
        {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
      </div>
      <div className="shrink-0 text-right text-sm">{children}</div>
    </div>
  )
}

export function LoadState({ loading, error }: { loading: boolean; error: unknown }) {
  if (error)
    return (
      <p className="rounded-lg border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm text-destructive">
        {error instanceof Error ? error.message : "Something went wrong."}
      </p>
    )
  if (loading)
    return (
      <p className="flex items-center gap-2 py-10 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" /> Loading…
      </p>
    )
  return null
}
