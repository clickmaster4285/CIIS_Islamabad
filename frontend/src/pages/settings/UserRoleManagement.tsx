import { useState } from "react"
import { Link, useNavigate } from "react-router-dom"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import {
  Eye,
  KeyRound,
  MoreHorizontal,
  Pencil,
  Search,
  Shield,
  Trash2,
  UserCheck,
  UserPlus,
  Users,
  UserX,
} from "lucide-react"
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
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { StaffAvatar } from "@/components/hr/staff-avatar"
import { ModulePermissionsDialog } from "@/components/settings/module-permissions-dialog"
import { LoadState, SettingsLayout, StatTile, StatusPill } from "@/components/settings/settings-ui"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { Badge } from "@/components/ui/badge"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { useToast } from "@/hooks/use-toast"
import { getStoredToken } from "@/lib/api"
import { getStoredUser } from "@/lib/auth"
import { isGlobalAdmin } from "@/lib/location-access"
import {
  canDeleteUser,
  deleteUser,
  fetchUsers,
  locationLabel,
  roleLabel,
  ROLE_OPTIONS,
  type ApiUser,
} from "@/lib/users-api"
import { ROUTES, getUserDetailPath, getUserEditPath } from "@/routes/config"

const ROLES: { name: string; desc: string; role: string }[] = [
  { name: "Super Admin", desc: "Full system access — all collectorates", role: "ADMIN" },
  { name: "IT Super Admin", desc: "Central Ops only — remote servers and live cameras", role: "IT_SUPERADMIN" },
  { name: "Location Administrator", desc: "Full access for one collectorate site", role: "LOCATION_ADMIN" },
  { name: "Operation Manager", desc: "Operations oversight", role: "OPERATION_MANAGER" },
  { name: "Inspector", desc: "Inspection and field ops", role: "INSPECTOR" },
  { name: "Collector", desc: "Collectorate level access", role: "COLLECTOR" },
  { name: "Deputy Collector", desc: "Deputy collectorate duties", role: "DEPUTY_COLLECTOR" },
  { name: "Assistant Collector", desc: "Assistant collectorate duties", role: "ASSISTANT_COLLECTOR" },
  { name: "Receptionist", desc: "Reception and front desk", role: "RECEPTIONIST" },
  { name: "Guard", desc: "Gate check-in and reception panel only", role: "GUARD" },
  { name: "Human Resource", desc: "HR module and personnel", role: "HR" },
  { name: "Warehouse Officer", desc: "Warehouse and inventory", role: "WAREHOUSE_OFFICER" },
  { name: "Detection Officer", desc: "Detection and enforcement", role: "DETECTION_OFFICER" },
  { name: "FIR Officer", desc: "FIR registration and records", role: "FIR_OFFICER" },
  { name: "Investigation Officer", desc: "Case investigation workflow", role: "INVESTIGATION_OFFICER" },
  { name: "Seizing Officer", desc: "Seizure and custody operations", role: "SEIZING_OFFICER" },
  { name: "PRAL", desc: "ASO portal, auction, and seizure data", role: "PRAL" },
]

const ALL = "__all__"
/** These roles always have their full set of pages. */
const isFixedRole = (role: string) => role === "ADMIN" || role === "IT_SUPERADMIN"

export default function UserRoleManagementPage() {
  const { toast } = useToast()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [search, setSearch] = useState("")
  const [roleFilter, setRoleFilter] = useState(ALL)
  const [statusFilter, setStatusFilter] = useState(ALL)
  const [tab, setTab] = useState("users")
  const [deleteTarget, setDeleteTarget] = useState<ApiUser | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [permissionsUser, setPermissionsUser] = useState<ApiUser | null>(null)
  const [rolePickRole, setRolePickRole] = useState<string | null>(null)

  const hasAuth = Boolean(getStoredToken())
  const canManageModules = isGlobalAdmin(getStoredUser()?.role)

  const {
    data: users = [],
    isLoading,
    error: loadError,
  } = useQuery({
    queryKey: ["users", "list"],
    queryFn: fetchUsers,
    enabled: hasAuth,
  })

  const openAddForm = () => {
    if (!hasAuth) {
      toast({
        title: "Sign in required",
        description: "Log in as Admin or HR to create users in the database.",
        variant: "destructive",
      })
      return
    }
    navigate(ROUTES.ADD_USER)
  }

  const openEditForm = (user: ApiUser) => {
    if (!hasAuth) {
      toast({
        title: "Sign in required",
        description: "Log in as Admin or HR to edit users.",
        variant: "destructive",
      })
      return
    }
    navigate(getUserEditPath(user.id))
  }

  const openView = (user: ApiUser) => {
    if (!hasAuth) return
    navigate(getUserDetailPath(user.id))
  }

  const openPermissions = (user: ApiUser) => {
    if (!canManageModules) {
      toast({
        title: "Super Admin only",
        description: "Only Super Admin can assign module permissions.",
        variant: "destructive",
      })
      return
    }
    setPermissionsUser(user)
  }

  const confirmDelete = async () => {
    if (!deleteTarget || !canDeleteUser(deleteTarget)) return
    setDeleting(true)
    try {
      await deleteUser(deleteTarget.id)
      await queryClient.invalidateQueries({ queryKey: ["users"] })
      toast({ title: "User deleted", description: deleteTarget.username })
      setDeleteTarget(null)
    } catch (e) {
      toast({
        title: "Delete failed",
        description: e instanceof Error ? e.message : "Could not delete user",
        variant: "destructive",
      })
    } finally {
      setDeleting(false)
    }
  }

  const showRole = (role: string) => {
    setSearch("")
    setStatusFilter(ALL)
    setRoleFilter(role)
    setTab("users")
  }

  const userRoles = [...new Set(users.map((u) => u.role))].sort((a, b) => roleLabel(a).localeCompare(roleLabel(b)))
  const activeCount = users.filter((u) => u.is_active).length

  const filteredUsers = users.filter((u) => {
    if (roleFilter !== ALL && u.role !== roleFilter) return false
    if (statusFilter !== ALL && u.is_active !== (statusFilter === "active")) return false
    const q = search.trim().toLowerCase()
    if (!q) return true
    return (
      u.username.toLowerCase().includes(q) ||
      (u.email || "").toLowerCase().includes(q) ||
      (u.full_name || "").toLowerCase().includes(q) ||
      roleLabel(u.role).toLowerCase().includes(q) ||
      locationLabel(u.location).toLowerCase().includes(q)
    )
  })

  // Every role in the central list, and any other role somebody still has.
  const roleCards = [...new Set([...ROLE_OPTIONS.map((o) => o.value), ...users.map((u) => u.role)])].map((role) => ({
    role,
    name: roleLabel(role),
    desc: ROLES.find((r) => r.role === role)?.desc ?? "",
  }))

  const rolePickUsers = rolePickRole ? users.filter((u) => u.role === rolePickRole) : []

  return (
    <SettingsLayout
      title="Users & Roles"
      description="Who can sign in, what role they have, and which modules they can open."
      actions={
        <Button type="button" onClick={openAddForm}>
          <UserPlus className="mr-2 h-4 w-4" />
          Add user
        </Button>
      }
    >
      <div className="space-y-6">
        <LoadState loading={isLoading && hasAuth} error={loadError} />
        {!isLoading && !loadError && (
          <>
            <div className="grid gap-4 sm:grid-cols-3">
              <StatTile icon={Users} label="All users" value={users.length} />
              <StatTile icon={UserCheck} label="Active" value={activeCount} tone="green" />
              <StatTile
                icon={UserX}
                label="Inactive"
                value={users.length - activeCount}
                tone={users.length > activeCount ? "amber" : "gray"}
              />
            </div>

            <Tabs value={tab} onValueChange={setTab}>
              <TabsList>
                <TabsTrigger value="users">
                  <Users className="mr-1.5 h-4 w-4" />
                  Users
                </TabsTrigger>
                <TabsTrigger value="roles">
                  <Shield className="mr-1.5 h-4 w-4" />
                  Roles
                </TabsTrigger>
              </TabsList>

              <TabsContent value="users" className="mt-4">
                <div className="overflow-hidden rounded-xl border bg-card shadow-sm">
                  <div className="flex flex-wrap items-center gap-3 border-b p-4">
                    <div className="relative min-w-[220px] flex-1">
                      <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
                      <Input
                        placeholder="Search name, username, email, location…"
                        aria-label="Search users"
                        className="pl-9"
                        value={search}
                        onChange={(e) => setSearch(e.target.value)}
                      />
                    </div>
                    <Select value={roleFilter} onValueChange={setRoleFilter}>
                      <SelectTrigger className="w-[210px]" aria-label="Role">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value={ALL}>All roles</SelectItem>
                        {(roleFilter === ALL || userRoles.includes(roleFilter) ? userRoles : [...userRoles, roleFilter]).map(
                          (r) => (
                            <SelectItem key={r} value={r}>
                              {roleLabel(r)}
                            </SelectItem>
                          )
                        )}
                      </SelectContent>
                    </Select>
                    <Select value={statusFilter} onValueChange={setStatusFilter}>
                      <SelectTrigger className="w-[140px]" aria-label="Status">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value={ALL}>Any status</SelectItem>
                        <SelectItem value="active">Active</SelectItem>
                        <SelectItem value="inactive">Inactive</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>

                  <Table>
                    <TableHeader>
                      <TableRow className="bg-muted/40 hover:bg-muted/40">
                        <TableHead className="pl-4">User</TableHead>
                        <TableHead>Role</TableHead>
                        <TableHead>Location</TableHead>
                        <TableHead>Modules</TableHead>
                        <TableHead>Status</TableHead>
                        <TableHead className="pr-4 text-right">Actions</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {filteredUsers.length === 0 ? (
                        <TableRow>
                          <TableCell colSpan={6} className="py-10 text-center text-muted-foreground">
                            {hasAuth ? "No users match." : "Sign in to see users."}
                          </TableCell>
                        </TableRow>
                      ) : (
                        filteredUsers.map((row: ApiUser) => (
                          <TableRow key={row.id} className="cursor-pointer" onClick={() => openView(row)}>
                            <TableCell className="pl-4">
                              <div className="flex items-center gap-3">
                                <StaffAvatar
                                  profileImage={row.profile_image}
                                  fullName={row.full_name?.trim() || row.username}
                                  className="h-9 w-9"
                                  fallbackClassName="bg-primary/10 text-xs font-medium text-primary"
                                />
                                <div className="min-w-0 max-w-[240px]">
                                  <p className="truncate font-medium">{row.full_name?.trim() || row.username}</p>
                                  <p className="truncate text-xs text-muted-foreground" title={row.email || undefined}>
                                    @{row.username}
                                    {row.email ? ` · ${row.email}` : ""}
                                  </p>
                                </div>
                              </div>
                            </TableCell>
                            <TableCell>
                              <Badge variant="secondary">{roleLabel(row.role)}</Badge>
                            </TableCell>
                            <TableCell className="text-muted-foreground">{locationLabel(row.location)}</TableCell>
                            <TableCell className="text-muted-foreground">
                              {isFixedRole(row.role)
                                ? "All for this role"
                                : (row.allowed_modules?.length ?? 0) > 0
                                  ? `${row.allowed_modules!.length} chosen`
                                  : "Role default"}
                            </TableCell>
                            <TableCell>
                              <div className="flex items-center gap-2">
                                <StatusPill tone={row.is_active ? "green" : "gray"}>
                                  {row.is_active ? "Active" : "Inactive"}
                                </StatusPill>
                              </div>
                            </TableCell>
                            <TableCell className="pr-4 text-right" onClick={(e) => e.stopPropagation()}>
                              <div className="flex justify-end gap-1">
                                <Button variant="ghost" size="sm" onClick={() => openEditForm(row)}>
                                  <Pencil className="mr-1.5 h-4 w-4" />
                                  Edit
                                </Button>
                                <DropdownMenu>
                                  <DropdownMenuTrigger asChild>
                                    <Button variant="ghost" size="icon" className="h-8 w-8" aria-label={`More actions for ${row.username}`}>
                                      <MoreHorizontal className="h-4 w-4" />
                                    </Button>
                                  </DropdownMenuTrigger>
                                  <DropdownMenuContent align="end">
                                    <DropdownMenuItem onClick={() => openView(row)}>
                                      <Eye className="mr-2 h-4 w-4" />
                                      View details
                                    </DropdownMenuItem>
                                    {canManageModules && (
                                      <DropdownMenuItem onClick={() => openPermissions(row)}>
                                        <KeyRound className="mr-2 h-4 w-4" />
                                        Module permissions
                                      </DropdownMenuItem>
                                    )}
                                    <DropdownMenuSeparator />
                                    <DropdownMenuItem
                                      className="text-destructive focus:text-destructive"
                                      disabled={!canDeleteUser(row)}
                                      onClick={() => setDeleteTarget(row)}
                                    >
                                      <Trash2 className="mr-2 h-4 w-4" />
                                      {canDeleteUser(row) ? "Delete" : "Cannot be deleted"}
                                    </DropdownMenuItem>
                                  </DropdownMenuContent>
                                </DropdownMenu>
                              </div>
                            </TableCell>
                          </TableRow>
                        ))
                      )}
                    </TableBody>
                  </Table>
                  <p className="border-t px-4 py-3 text-xs text-muted-foreground">
                    Showing {filteredUsers.length} of {users.length} users
                  </p>
                </div>
              </TabsContent>

              <TabsContent value="roles" className="mt-4">
                {canManageModules && (
                  <p className="mb-4 text-sm text-muted-foreground">
                    Add, rename or switch off roles in{" "}
                    <Link to={ROUTES.LISTS_OPTIONS} className="font-medium text-primary hover:underline">
                      Lists &amp; Options
                    </Link>
                    .
                  </p>
                )}
                <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
                  {roleCards.map((row) => {
                    const count = users.filter((u) => u.role === row.role).length
                    return (
                      <div key={row.role} className="flex flex-col rounded-xl border bg-card p-4 shadow-sm">
                        <div className="flex items-start justify-between gap-2">
                          <p className="font-semibold">{row.name}</p>
                          <StatusPill tone={count ? "blue" : "gray"}>
                            {count} user{count === 1 ? "" : "s"}
                          </StatusPill>
                        </div>
                        <p className="mt-1 text-sm text-muted-foreground">{row.desc}</p>
                        <div className="mt-auto flex gap-2 pt-4">
                          <Button variant="outline" size="sm" disabled={!count} onClick={() => showRole(row.role)}>
                            Show users
                          </Button>
                          {canManageModules && row.role !== "ADMIN" && (
                            <Button variant="ghost" size="sm" disabled={!count} onClick={() => setRolePickRole(row.role)}>
                              Permissions
                            </Button>
                          )}
                        </div>
                      </div>
                    )
                  })}
                </div>
              </TabsContent>
            </Tabs>
          </>
        )}
      </div>

      <ModulePermissionsDialog
        user={permissionsUser}
        open={Boolean(permissionsUser)}
        onOpenChange={(open) => {
          if (!open) setPermissionsUser(null)
        }}
        onSaved={() => {
          void queryClient.invalidateQueries({ queryKey: ["users"] })
        }}
      />

      <Dialog open={Boolean(rolePickRole)} onOpenChange={(open) => !open && setRolePickRole(null)}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>Select user</DialogTitle>
            <DialogDescription>
              Choose a {rolePickRole ? roleLabel(rolePickRole) : ""} user to edit module permissions.
            </DialogDescription>
          </DialogHeader>
          <div className="max-h-72 space-y-1 overflow-y-auto">
            {rolePickUsers.length === 0 ? (
              <p className="text-sm text-muted-foreground py-4 text-center">No users with this role.</p>
            ) : (
              rolePickUsers.map((u) => (
                <button
                  key={u.id}
                  type="button"
                  className="flex w-full items-center justify-between rounded-md px-3 py-2 text-left text-sm hover:bg-muted"
                  onClick={() => {
                    setRolePickRole(null)
                    openPermissions(u)
                  }}
                >
                  <span className="font-medium">{u.full_name?.trim() || u.username}</span>
                  <span className="text-muted-foreground">{u.username}</span>
                </button>
              ))
            )}
          </div>
        </DialogContent>
      </Dialog>

      <AlertDialog open={Boolean(deleteTarget)} onOpenChange={(open) => !open && setDeleteTarget(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete user?</AlertDialogTitle>
            <AlertDialogDescription>
              Remove access for{" "}
              <strong>{deleteTarget?.full_name?.trim() || deleteTarget?.username}</strong>? Admin
              accounts cannot be deleted.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deleting}>Cancel</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              disabled={deleting}
              onClick={(e) => {
                e.preventDefault()
                void confirmDelete()
              }}
            >
              {deleting ? "Deleting…" : "Delete"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </SettingsLayout>
  )
}
