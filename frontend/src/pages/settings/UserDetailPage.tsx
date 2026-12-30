import { useState, type ReactNode } from "react"
import { Link, useNavigate, useParams } from "react-router-dom"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import {
  ArrowLeft,
  Briefcase,
  CalendarDays,
  Clock,
  History,
  KeyRound,
  LayoutGrid,
  Loader2,
  Mail,
  MapPin,
  MoreHorizontal,
  Pencil,
  Phone,
  Trash2,
  UserRound,
} from "lucide-react"
import { ModulePageLayout } from "@/components/dashboard/module-page-layout"
import { StaffAvatar } from "@/components/hr/staff-avatar"
import { ModulePermissionsDialog } from "@/components/settings/module-permissions-dialog"
import { InfoRow, LoadState, SettingsSection, StatTile, StatusPill } from "@/components/settings/settings-ui"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { useToast } from "@/hooks/use-toast"
import { getStoredToken } from "@/lib/api"
import { getStoredUser } from "@/lib/auth"
import { ACTIVITY_KINDS, describeActivity } from "@/lib/activity-label"
import { fetchActivityLogs } from "@/lib/logs-api"
import { isPathAllowedForRole } from "@/lib/role-access"
import { ROUTES, getActivityLogDetailPath, getUserEditPath } from "@/routes/config"
import {
  canDeleteUser,
  deleteUser,
  fetchUserById,
  formatDateTime,
  formatUserDate,
  locationLabel,
  pickUserContact,
  roleLabel,
} from "@/lib/users-api"

const RECENT = 6

function DetailGrid({ children }: { children: ReactNode }) {
  return <dl className="grid gap-x-6 gap-y-5 sm:grid-cols-2 xl:grid-cols-3">{children}</dl>
}

function DetailRow({ label, value }: { label: string; value?: string | null }) {
  const text = value?.trim()
  return (
    <div className="min-w-0">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className={text ? "mt-0.5 break-words text-sm font-medium" : "mt-0.5 text-sm italic text-muted-foreground"}>
        {text || "Not added"}
      </dd>
    </div>
  )
}

function RecentActivity({ username }: { username: string }) {
  const { data, isLoading } = useQuery({
    queryKey: ["activity-logs", "user", username],
    queryFn: () => fetchActivityLogs({ username, page_size: 100 }),
  })
  // The server also returns longer names that contain this one (ali, khalid).
  // Calls the app makes by itself (reads, GPS heartbeats) are not something the user did.
  const logs = (data?.results ?? [])
    .filter((l) => l.username === username && !/^GET |\/heartbeat/.test(l.action))
    .slice(0, RECENT)
  return (
    <SettingsSection icon={History} title="Recent activity">
      {isLoading ? (
        <LoadState loading error={null} />
      ) : logs.length === 0 ? (
        <p className="text-sm text-muted-foreground">No recent activity found.</p>
      ) : (
        <ul className="space-y-3">
          {logs.map((log) => {
            const what = describeActivity(log.action)
            return (
              <li key={log.id}>
                <Link
                  to={`${getActivityLogDetailPath(log.id)}?username=${encodeURIComponent(username)}`}
                  className="-mx-2 block rounded-md px-2 py-1 hover:bg-muted/60"
                >
                  <span className="flex items-center justify-between gap-2">
                    <StatusPill tone={ACTIVITY_KINDS[what.kind].tone}>{what.label}</StatusPill>
                    <span className="text-xs text-muted-foreground">{formatDateTime(log.time)}</span>
                  </span>
                  {what.detail && (
                    <span className="mt-1 block truncate text-xs text-muted-foreground" title={what.detail}>
                      {what.detail}
                    </span>
                  )}
                </Link>
              </li>
            )
          })}
        </ul>
      )}
    </SettingsSection>
  )
}

function displayPhone(phone: string | undefined, cell?: string): string {
  const c = cell?.trim()
  if (c && !/^0+$/.test(c)) return c
  return !phone || /^0+$/.test(phone) ? "" : phone
}

export default function UserDetailPage() {
  const { id } = useParams<{ id: string }>()
  const navigate = useNavigate()
  const { toast } = useToast()
  const queryClient = useQueryClient()
  const userId = id ? parseInt(id, 10) : NaN
  const hasAuth = Boolean(getStoredToken())
  const [deleteOpen, setDeleteOpen] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [modulesOpen, setModulesOpen] = useState(false)

  const { data: user, isLoading, isError } = useQuery({
    queryKey: ["users", userId],
    queryFn: () => fetchUserById(userId),
    enabled: hasAuth && Number.isInteger(userId),
  })

  const me = getStoredUser()
  const canSeeLogs = isPathAllowedForRole(ROUTES.LOGS, me?.role, me?.allowed_modules)

  const breadcrumbs = [
    { label: "System Configuration" },
    { label: "Users & Roles", href: ROUTES.USER_ROLE_MANAGEMENT },
    { label: "User Details" },
  ]

  const handleDelete = async () => {
    if (!user || !canDeleteUser(user)) return
    setDeleting(true)
    try {
      await deleteUser(user.id)
      await queryClient.invalidateQueries({ queryKey: ["users"] })
      toast({ title: "User deleted" })
      navigate(ROUTES.USER_ROLE_MANAGEMENT)
    } catch (e) {
      toast({
        title: "Delete failed",
        description: e instanceof Error ? e.message : "Unknown error",
        variant: "destructive",
      })
    } finally {
      setDeleting(false)
      setDeleteOpen(false)
    }
  }

  if (!hasAuth) {
    return (
      <ModulePageLayout
        title="User Details"
        description="Sign in as Admin or HR"
        breadcrumbs={breadcrumbs}
      >
        <p className="text-sm text-amber-700 bg-amber-50 border border-amber-200 rounded-md px-3 py-2">
          Sign in with an Admin or HR account to view users.
        </p>
        <Button variant="outline" asChild className="mt-4">
          <Link to={ROUTES.USER_ROLE_MANAGEMENT}>Back to Users</Link>
        </Button>
      </ModulePageLayout>
    )
  }

  if (isLoading) {
    return (
      <ModulePageLayout title="User Details" description="Loading…" breadcrumbs={breadcrumbs}>
        <p className="text-sm text-muted-foreground flex items-center gap-2 py-8">
          <Loader2 className="h-4 w-4 animate-spin" />
          Loading user…
        </p>
      </ModulePageLayout>
    )
  }

  if (isError || !user) {
    return (
      <ModulePageLayout title="User Details" description="User not found" breadcrumbs={breadcrumbs}>
        <Button variant="outline" asChild>
          <Link to={ROUTES.USER_ROLE_MANAGEMENT}>Back to Users</Link>
        </Button>
      </ModulePageLayout>
    )
  }

  const name = user.full_name?.trim() || user.username
  const deletable = canDeleteUser(user)
  const isSuperAdmin = getStoredUser()?.role === "ADMIN"
  const fixedRole = user.role === "ADMIN" || user.role === "IT_SUPERADMIN"
  const modules = user.allowed_modules ?? []
  const location = user.role === "ADMIN" && !user.location ? "All locations" : locationLabel(user.location)
  const phone = pickUserContact(user)
  const email = user.email?.trim()
  const details = [
    user.full_name,
    user.cnic,
    user.address,
    phone,
    email,
    user.designation,
    user.employee_id,
    user.posting_date,
    user.collectorate,
  ]
  const missing = details.filter((v) => !v?.trim()).length

  return (
    <ModulePageLayout
      title="User Details"
      description="Profile, access and recent activity of this account."
      breadcrumbs={breadcrumbs}
      actions={
        <Button variant="outline" asChild>
          <Link to={ROUTES.USER_ROLE_MANAGEMENT}>
            <ArrowLeft className="mr-2 h-4 w-4" />
            All users
          </Link>
        </Button>
      }
    >
      <div className="space-y-6">
        <div className="flex flex-col gap-5 rounded-xl border bg-card p-5 shadow-sm lg:flex-row lg:items-center">
          <StaffAvatar
            profileImage={user.profile_image}
            fullName={name}
            className="h-20 w-20 shrink-0"
            fallbackClassName="bg-primary/10 text-2xl font-semibold text-primary"
          />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="break-words text-xl font-semibold">{name}</h2>
              <StatusPill tone={user.is_active ? "green" : "gray"}>{user.is_active ? "Active" : "Inactive"}</StatusPill>
              {!deletable && <StatusPill tone="blue">Protected account</StatusPill>}
            </div>
            <p className="mt-1 text-sm text-muted-foreground">
              @{user.username} · {roleLabel(user.role)}
            </p>
            <div className="mt-3 flex flex-wrap gap-x-5 gap-y-1.5 text-sm">
              {email && (
                <a href={`mailto:${email}`} className="flex min-w-0 items-center gap-1.5 hover:text-primary">
                  <Mail className="h-4 w-4 shrink-0 text-muted-foreground" />
                  <span className="break-all">{email}</span>
                </a>
              )}
              {phone && (
                <a href={`tel:${phone}`} className="flex items-center gap-1.5 hover:text-primary">
                  <Phone className="h-4 w-4 text-muted-foreground" />
                  {phone}
                </a>
              )}
              <span className="flex items-center gap-1.5">
                <MapPin className="h-4 w-4 text-muted-foreground" />
                {location}
              </span>
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <Button asChild>
              <Link to={getUserEditPath(user.id)}>
                <Pencil className="mr-2 h-4 w-4" />
                Edit user
              </Link>
            </Button>
            {(isSuperAdmin || deletable) && (!fixedRole || deletable) && (
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button variant="outline" size="icon" aria-label="More actions">
                    <MoreHorizontal className="h-4 w-4" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                  {isSuperAdmin && !fixedRole && (
                    <DropdownMenuItem onClick={() => setModulesOpen(true)}>
                      <KeyRound className="mr-2 h-4 w-4" />
                      Module permissions
                    </DropdownMenuItem>
                  )}
                  {deletable && (
                    <DropdownMenuItem
                      className="text-destructive focus:text-destructive"
                      onClick={() => setDeleteOpen(true)}
                    >
                      <Trash2 className="mr-2 h-4 w-4" />
                      Delete user
                    </DropdownMenuItem>
                  )}
                </DropdownMenuContent>
              </DropdownMenu>
            )}
          </div>
        </div>

        <div className="grid gap-4 sm:grid-cols-3">
          <StatTile
            icon={Clock}
            label="Last login"
            value={user.last_login ? new Date(user.last_login).toLocaleDateString("en-GB") : "Not recorded yet"}
            hint={
              user.last_login
                ? new Date(user.last_login).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })
                : undefined
            }
            tone={user.last_login ? "blue" : "gray"}
          />
          <StatTile
            icon={LayoutGrid}
            label="Modules"
            value={fixedRole ? "All for this role" : modules.length ? `${modules.length} chosen` : "Role default"}
          />
          <StatTile icon={CalendarDays} label="Account created" value={user.date_joined ? new Date(user.date_joined).toLocaleDateString("en-GB") : "—"} />
        </div>

        {missing > 0 && (
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-900 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-200">
            <span>
              {missing} of {details.length} main profile details {missing === 1 ? "is" : "are"} not filled in.
            </span>
            <Link to={getUserEditPath(user.id)} className="font-medium underline underline-offset-4">
              Complete the profile
            </Link>
          </div>
        )}

        <div className="grid items-start gap-6 lg:grid-cols-3">
          <div className="space-y-6 lg:col-span-2">
            <SettingsSection icon={UserRound} title="Personal">
              <DetailGrid>
                <DetailRow label="Full name" value={user.full_name} />
                <DetailRow label="CNIC" value={user.cnic} />
                <DetailRow label="Address" value={user.address} />
              </DetailGrid>
            </SettingsSection>
            <SettingsSection icon={Phone} title="Contact">
              <DetailGrid>
                <DetailRow label="Email" value={email} />
                <DetailRow label="Cell no" value={displayPhone(user.phone, user.cell_no)} />
                <DetailRow label="Fax no" value={user.fax_no} />
                <DetailRow label="Office phone 1" value={user.office_phone_1} />
                <DetailRow label="Office phone 2" value={user.office_phone_2} />
              </DetailGrid>
            </SettingsSection>
            <SettingsSection icon={Briefcase} title="Employment">
              <DetailGrid>
                <DetailRow label="Designation" value={user.designation} />
                <DetailRow label="Employee ID" value={user.employee_id} />
                <DetailRow label="Collectorate" value={user.collectorate} />
                <DetailRow label="Posting date" value={user.posting_date && formatUserDate(user.posting_date)} />
                <DetailRow label="Effective date" value={user.effective_date && formatUserDate(user.effective_date)} />
                <DetailRow label="Role in WeBOC" value={user.we_boc_role} />
              </DetailGrid>
            </SettingsSection>
          </div>

          <div className="space-y-6">
            <SettingsSection icon={KeyRound} title="Access">
              <InfoRow label="Role">{roleLabel(user.role)}</InfoRow>
              <InfoRow label="Location">{location}</InfoRow>
              <div className="pt-3">
                <p className="text-sm font-medium">Modules</p>
                {!fixedRole && modules.length > 0 ? (
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    {modules.map((m) => (
                      <Badge key={m} variant="secondary">
                        {m}
                      </Badge>
                    ))}
                  </div>
                ) : (
                  <p className="mt-1 text-sm text-muted-foreground">
                    {fixedRole ? "This role always has its full set of pages." : "The normal pages of this role."}
                  </p>
                )}
                {isSuperAdmin && !fixedRole && (
                  <Button variant="outline" size="sm" className="mt-3" onClick={() => setModulesOpen(true)}>
                    Change modules
                  </Button>
                )}
              </div>
            </SettingsSection>
            {canSeeLogs && <RecentActivity username={user.username} />}
          </div>
        </div>
      </div>

      <ModulePermissionsDialog
        user={user}
        open={modulesOpen}
        onOpenChange={setModulesOpen}
        onSaved={() => void queryClient.invalidateQueries({ queryKey: ["users"] })}
      />

      <AlertDialog open={deleteOpen} onOpenChange={setDeleteOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete user?</AlertDialogTitle>
            <AlertDialogDescription>
              This removes access for{" "}
              <strong>{user.full_name?.trim() || user.username}</strong> (@{user.username}). They will not be able to sign in any more.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deleting}>Cancel</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              disabled={deleting}
              onClick={(e) => {
                e.preventDefault()
                void handleDelete()
              }}
            >
              {deleting ? "Deleting…" : "Delete"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </ModulePageLayout>
  )
}
