import { optionsWith } from "@/lib/lists"
import { useEffect, useMemo, useState, type ReactNode } from "react"
import { Link, useNavigate, useParams } from "react-router-dom"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import {
  ArrowLeft,
  Briefcase,
  Check,
  Copy,
  Eye,
  EyeOff,
  Info,
  KeyRound,
  Loader2,
  Phone,
  RefreshCw,
  Save,
  Trash2,
  UserPlus,
  UserRound,
  Users,
} from "lucide-react"
import { ModulePageLayout } from "@/components/dashboard/module-page-layout"
import { CreateEmployeeLoginForm } from "@/components/hr/CreateEmployeeLoginForm"
import { StaffAvatar } from "@/components/hr/staff-avatar"
import { InfoRow, LoadState, SettingsSection, StatusPill } from "@/components/settings/settings-ui"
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
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import { useToast } from "@/hooks/use-toast"
import { getStoredToken } from "@/lib/api"
import { getStoredUser } from "@/lib/auth"
import { isLocationAdmin, rolesAvailableToLocationAdmin } from "@/lib/location-access"
import { generateStaffLoginPassword, usernameFromFullName } from "@/lib/staff-api"
import {
  COLLECTORATE_OPTIONS,
  LOCATION_OPTIONS,
  ROLE_OPTIONS,
  WEBOC_ROLE_OPTIONS,
  canDeleteUser,
  createUser,
  deleteUser,
  fetchUserById,
  locationLabel,
  roleLabel,
  updateUser,
  type ApiUser,
} from "@/lib/users-api"
import { cn } from "@/lib/utils"
import { ROUTES, getUserDetailPath } from "@/routes/config"

type FormState = {
  username: string
  password: string
  full_name: string
  cnic: string
  office_phone_1: string
  office_phone_2: string
  fax_no: string
  cell_no: string
  email: string
  address: string
  designation: string
  employee_id: string
  posting_date: string
  role: string
  location: string
  collectorate: string
  effective_date: string
  we_boc_role: string
  is_active: boolean
}
type Errors = Partial<Record<keyof FormState, string>>
type Option = { value: string; label: string }

const FIELD_ID: Record<keyof FormState, string> = {
  full_name: "user-name",
  cnic: "user-cnic",
  address: "user-address",
  username: "user-username",
  password: "user-password",
  role: "user-role",
  location: "user-location",
  is_active: "user-active",
  email: "user-email",
  cell_no: "user-cell",
  office_phone_1: "office-phone-1",
  office_phone_2: "office-phone-2",
  fax_no: "user-fax",
  designation: "user-designation",
  employee_id: "user-employee-id",
  collectorate: "user-collectorate",
  we_boc_role: "user-weboc-role",
  posting_date: "user-posting-date",
  effective_date: "user-effective-date",
}
/** Top to bottom, to jump to the first mistake. */
const FIELD_ORDER = Object.keys(FIELD_ID) as (keyof FormState)[]

function newUserForm(location: string): FormState {
  return {
    username: "",
    password: generateStaffLoginPassword(),
    full_name: "",
    cnic: "",
    office_phone_1: "",
    office_phone_2: "",
    fax_no: "",
    cell_no: "",
    email: "",
    address: "",
    designation: "",
    employee_id: "",
    posting_date: "",
    role: "",
    location,
    collectorate: "",
    effective_date: "",
    we_boc_role: "",
    is_active: true,
  }
}

const realPhone = (v: string | undefined) => (!v || /^0+$/.test(v) ? "" : v)

/** Saved text in the spelling of the matching option (peshawar -> PESHAWAR); anything else is kept as it is. */
function matchOption(options: readonly Option[], saved: string | undefined): string {
  const v = (saved ?? "").trim()
  const key = v.toLowerCase()
  return options.find((o) => o.value.toLowerCase() === key || o.label.toLowerCase() === key)?.value ?? v
}

function formFromUser(user: ApiUser): FormState {
  const role = matchOption(ROLE_OPTIONS, user.role)
  return {
    username: user.username,
    password: "",
    full_name: user.full_name ?? "",
    cnic: user.cnic ?? "",
    office_phone_1: user.office_phone_1 ?? "",
    office_phone_2: user.office_phone_2 ?? "",
    fax_no: user.fax_no ?? "",
    cell_no: realPhone(user.cell_no) || realPhone(user.phone),
    email: user.email ?? "",
    address: user.address ?? "",
    designation: user.designation ?? "",
    employee_id: user.employee_id ?? "",
    posting_date: user.posting_date ?? "",
    role,
    location: role === "ADMIN" ? "" : matchOption(LOCATION_OPTIONS, user.location),
    collectorate: matchOption(COLLECTORATE_OPTIONS, user.collectorate),
    effective_date: user.effective_date ?? "",
    we_boc_role: matchOption(WEBOC_ROLE_OPTIONS, user.we_boc_role),
    is_active: user.is_active,
  }
}

/** Puts "username: already taken; email: ..." from the server under the right fields. */
function serverErrors(message: string): Errors {
  const found: Errors = {}
  for (const part of message.split("; ")) {
    const m = part.match(/^(\w+): (.+)$/)
    if (m && m[1] in FIELD_ID) found[m[1] as keyof FormState] = m[2]
  }
  return found
}

function Field({
  name,
  label,
  required,
  hint,
  error,
  className,
  children,
}: {
  name: keyof FormState
  label: string
  required?: boolean
  hint?: ReactNode
  error?: string
  className?: string
  children: ReactNode
}) {
  return (
    <div className={cn("min-w-0 space-y-2", className)}>
      <Label htmlFor={FIELD_ID[name]}>
        {label}
        {required && <span className="text-destructive"> *</span>}
      </Label>
      {children}
      {error ? (
        <p id={`${FIELD_ID[name]}-error`} className="text-xs text-destructive">
          {error}
        </p>
      ) : (
        hint && <p className="text-xs text-muted-foreground">{hint}</p>
      )}
    </div>
  )
}

const NONE = "__none__"

/** Dropdown that also shows a saved value missing from the list, so nothing saved is hidden or lost. */
function OptionSelect({
  name,
  value,
  options,
  placeholder,
  onChange,
  clearable,
  disabled,
  error,
}: {
  name: keyof FormState
  value: string
  options: readonly Option[]
  placeholder: string
  onChange: (value: string) => void
  clearable?: boolean
  disabled?: boolean
  error?: string
}) {
  const known = !value || options.some((o) => o.value === value)
  return (
    <Select value={value} onValueChange={(v) => {
        // Radix reports "" when saved data arrives before the options; that is never a real choice.
        if (v !== "") onChange(v === NONE ? "" : v)
      }}
      disabled={disabled}
    >
      <SelectTrigger
        id={FIELD_ID[name]}
        className="w-full"
        aria-invalid={Boolean(error)}
        aria-describedby={error ? `${FIELD_ID[name]}-error` : undefined}
      >
        <SelectValue placeholder={placeholder} />
      </SelectTrigger>
      <SelectContent>
        {clearable && value && (
          <SelectItem value={NONE}>
            <span className="text-muted-foreground">None</span>
          </SelectItem>
        )}
        {!known && <SelectItem value={value}>{value.replace(/_/g, " ")}</SelectItem>}
        {options.map((o) => (
          <SelectItem key={o.value} value={o.value}>
            {o.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}

export default function UserFormPage() {
  const { id } = useParams<{ id: string }>()
  const userId = id ? parseInt(id, 10) : NaN
  const isEditing = Number.isInteger(userId)
  const hasAuth = Boolean(getStoredToken())

  // Always read the user again from the server: an older copy from another page may be out of date.
  const { data: user, error, isFetchedAfterMount } = useQuery({
    queryKey: ["users", userId],
    queryFn: () => fetchUserById(userId),
    enabled: isEditing && hasAuth,
    refetchOnMount: "always",
  })

  const ready = !isEditing || (isFetchedAfterMount && user && !error)
  return (
    <ModulePageLayout
      title={isEditing ? "Edit User" : "Add User"}
      description={
        isEditing ? "Change the account, access and profile of this user." : "Give someone a login for this system."
      }
      breadcrumbs={[
        { label: "System Configuration" },
        { label: "Users & Roles", href: ROUTES.USER_ROLE_MANAGEMENT },
        { label: isEditing ? "Edit User" : "Add User" },
      ]}
      actions={
        <Button variant="outline" asChild>
          <Link to={ROUTES.USER_ROLE_MANAGEMENT}>
            <ArrowLeft className="mr-2 h-4 w-4" />
            All users
          </Link>
        </Button>
      }
    >
      {!hasAuth ? (
        <p className="rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
          Sign in with an Admin or HR account to add or edit users.
        </p>
      ) : !ready ? (
        <LoadState loading error={error} />
      ) : isEditing ? (
        <UserForm key={userId} user={user} />
      ) : (
        <AddUser />
      )}
    </ModulePageLayout>
  )
}

function AddUser() {
  const navigate = useNavigate()
  const { toast } = useToast()
  const queryClient = useQueryClient()
  const [fromEmployee, setFromEmployee] = useState(true)
  const choices = [
    {
      employee: true,
      icon: Users,
      title: "From an employee",
      desc: "The person is already in Human Resource. Name and details are taken from there.",
    },
    {
      employee: false,
      icon: UserPlus,
      title: "New person",
      desc: "Not in the employee list. You fill in the details yourself.",
    },
  ]
  return (
    <div className="space-y-6">
      <div role="radiogroup" aria-label="Who is this login for?" className="grid gap-4 sm:grid-cols-2">
        {choices.map(({ employee, icon: Icon, title, desc }) => {
          const active = employee === fromEmployee
          return (
            <button
              key={title}
              type="button"
              role="radio"
              aria-checked={active}
              onClick={() => setFromEmployee(employee)}
              className={cn(
                "flex items-start gap-4 rounded-xl border bg-card p-4 text-left shadow-sm transition-colors",
                active ? "border-primary ring-1 ring-primary" : "hover:border-primary/40"
              )}
            >
              <span
                className={cn(
                  "flex h-10 w-10 shrink-0 items-center justify-center rounded-lg",
                  active ? "bg-primary text-primary-foreground" : "bg-muted text-muted-foreground"
                )}
              >
                <Icon className="h-5 w-5" />
              </span>
              <span>
                <span className="block font-semibold">{title}</span>
                <span className="block text-sm text-muted-foreground">{desc}</span>
              </span>
            </button>
          )
        })}
      </div>
      {fromEmployee ? (
        <SettingsSection
          icon={KeyRound}
          title="Create login from employee"
          description="Role and location are asked only when the employee record does not have them."
        >
          <CreateEmployeeLoginForm
            allowSelectEmployee
            onSuccess={async (loginId, staffName) => {
              toast({ title: "Login created", description: `${staffName} can sign in as ${loginId}.` })
              await queryClient.invalidateQueries({ queryKey: ["users"] })
              await queryClient.invalidateQueries({ queryKey: ["staff"] })
              navigate(ROUTES.USER_ROLE_MANAGEMENT)
            }}
          />
        </SettingsSection>
      ) : (
        <UserForm />
      )}
    </div>
  )
}

function UserForm({ user }: { user?: ApiUser }) {
  const navigate = useNavigate()
  const { toast } = useToast()
  const queryClient = useQueryClient()
  const actor = getStoredUser()
  const locationLocked = isLocationAdmin(actor?.role)
  const isEditing = Boolean(user)
  const isSelf = Boolean(user && user.username === actor?.username)

  // Filled once from the saved user; later background refreshes must not overwrite what is being typed.
  const [saved] = useState<FormState>(() =>
    user ? formFromUser(user) : newUserForm((locationLocked && actor?.location) || "ISLAMABAD")
  )
  const [form, setForm] = useState<FormState>(saved)
  const [errors, setErrors] = useState<Errors>({})
  const [usernameEdited, setUsernameEdited] = useState(false)
  const [changePassword, setChangePassword] = useState(!isEditing)
  const [showPassword, setShowPassword] = useState(true)
  const [passwordCopied, setPasswordCopied] = useState(false)
  const [deleteOpen, setDeleteOpen] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [saving, setSaving] = useState(false)

  const changed = FIELD_ORDER.filter((k) => form[k] !== saved[k]).length
  const roles = useMemo(() => {
    if (!locationLocked) return ROLE_OPTIONS
    const allowed = new Set<string>(rolesAvailableToLocationAdmin())
    return ROLE_OPTIONS.filter((r) => allowed.has(r.value))
  }, [locationLocked])

  useEffect(() => {
    if (!changed || saving) return
    const warn = (e: BeforeUnloadEvent) => e.preventDefault()
    window.addEventListener("beforeunload", warn)
    return () => window.removeEventListener("beforeunload", warn)
  }, [changed, saving])

  const set = <K extends keyof FormState>(key: K, value: FormState[K]) => {
    setForm((p) => ({ ...p, [key]: value }))
    setErrors((p) => ({ ...p, [key]: undefined }))
  }

  const showErrors = (found: Errors) => {
    setErrors(found)
    const first = FIELD_ORDER.find((k) => found[k])
    if (first) document.getElementById(FIELD_ID[first])?.focus()
  }

  const text = (name: Exclude<keyof FormState, "is_active">, extra?: React.ComponentProps<typeof Input>) => (
    <Input
      id={FIELD_ID[name]}
      value={form[name]}
      onChange={(e) => set(name, e.target.value)}
      aria-invalid={Boolean(errors[name])}
      aria-describedby={errors[name] ? `${FIELD_ID[name]}-error` : undefined}
      {...extra}
    />
  )

  const onSave = async () => {
    const found: Errors = {}
    if (!form.username.trim()) found.username = "Enter a username."
    if (!isEditing || form.password) {
      if (form.password.length < 8) found.password = "Use at least 8 characters."
      else if (/^\d+$/.test(form.password)) found.password = "Do not use only numbers."
    }
    if (!form.full_name.trim()) found.full_name = "Enter the full name."
    if (!isEditing && !form.email.trim()) found.email = "Enter an email address."
    if (!form.role) found.role = "Choose a role."
    if (form.role !== "ADMIN" && !form.location) found.location = "Choose a location."
    if (Object.keys(found).length) {
      showErrors(found)
      return
    }

    setSaving(true)
    try {
      const payload = {
        username: form.username.trim(),
        email: form.email.trim(),
        role: form.role,
        location: form.role === "ADMIN" ? "" : form.location,
        phone: form.cell_no.trim() || undefined,
        full_name: form.full_name.trim(),
        cnic: form.cnic.trim(),
        office_phone_1: form.office_phone_1.trim(),
        office_phone_2: form.office_phone_2.trim(),
        fax_no: form.fax_no.trim(),
        cell_no: form.cell_no.trim(),
        address: form.address.trim(),
        designation: form.designation.trim(),
        employee_id: form.employee_id.trim(),
        posting_date: form.posting_date || null,
        collectorate: form.collectorate,
        effective_date: form.effective_date || null,
        we_boc_role: form.we_boc_role,
      }
      if (user) {
        await updateUser(user.id, {
          ...payload,
          password: form.password || undefined,
          is_active: form.is_active,
          // Role change drops custom module grants so the role's default sidebar applies.
          ...(user.role !== form.role ? { allowed_modules: [] } : {}),
        })
      } else {
        await createUser({ ...payload, password: form.password })
      }
      await queryClient.invalidateQueries({ queryKey: ["users"] })
      toast({ title: user ? "Changes saved" : "User created" })
      navigate(user ? getUserDetailPath(user.id) : ROUTES.USER_ROLE_MANAGEMENT)
    } catch (e) {
      const message = e instanceof Error ? e.message : "Unknown error"
      showErrors(serverErrors(message))
      toast({ title: user ? "Not saved" : "User not created", description: message, variant: "destructive" })
    } finally {
      setSaving(false)
    }
  }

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

  const name = form.full_name.trim() || form.username || "New user"
  const losesModules = Boolean(user && user.role !== form.role && user.allowed_modules?.length)
  const grid = "grid gap-x-4 gap-y-5 sm:grid-cols-2"

  return (
    <form
      noValidate
      className="grid items-start gap-6 lg:grid-cols-3"
      onSubmit={(e) => {
        e.preventDefault()
        void onSave()
      }}
    >
      <div className="space-y-6 lg:col-span-2">
        <SettingsSection icon={UserRound} title="Personal">
          <div className={grid}>
            <Field name="full_name" label="Full name" required error={errors.full_name}>
              {text("full_name", {
                placeholder: "e.g. Umar Farooq",
                onChange: (e) => {
                  set("full_name", e.target.value)
                  if (!isEditing && !usernameEdited) set("username", usernameFromFullName(e.target.value))
                },
              })}
            </Field>
            <Field name="cnic" label="CNIC" error={errors.cnic}>
              {text("cnic", { placeholder: "e.g. 35202-1234567-1" })}
            </Field>
            <Field name="address" label="Address" error={errors.address} className="sm:col-span-2">
              <Textarea
                id={FIELD_ID.address}
                value={form.address}
                onChange={(e) => set("address", e.target.value)}
                placeholder="Residential or office address"
                rows={2}
              />
            </Field>
          </div>
        </SettingsSection>

        <SettingsSection icon={KeyRound} title="Login & access" description="How this person signs in and what they can see">
          <div className={grid}>
            <Field
              name="username"
              label="Username"
              required
              error={errors.username}
              hint={isEditing ? undefined : "Made from the name; you can change it."}
            >
              {text("username", {
                autoComplete: "off",
                placeholder: "e.g. umar.farooq",
                onChange: (e) => {
                  setUsernameEdited(true)
                  set("username", e.target.value)
                },
              })}
            </Field>
            <Field
              name="password"
              label={isEditing ? "Password" : "Temporary password"}
              required={!isEditing}
              error={errors.password}
              hint={
                changePassword
                  ? isEditing
                    ? "Copy it now and give it to the user. It cannot be seen again after saving."
                    : "Copy it now and give it to the user."
                  : undefined
              }
            >
              {changePassword ? (
                <div className="relative">
                  {text("password", {
                    type: showPassword ? "text" : "password",
                    autoComplete: "new-password",
                    className: "pr-24 font-mono",
                  })}
                  <div className="absolute right-1 top-1/2 flex -translate-y-1/2">
                    {[
                      {
                        label: "Make a new password",
                        icon: RefreshCw,
                        run: () => set("password", generateStaffLoginPassword()),
                      },
                      {
                        label: showPassword ? "Hide password" : "Show password",
                        icon: showPassword ? EyeOff : Eye,
                        run: () => setShowPassword((v) => !v),
                      },
                      {
                        label: "Copy password",
                        icon: passwordCopied ? Check : Copy,
                        run: () =>
                          void navigator.clipboard.writeText(form.password).then(
                            () => {
                              setPasswordCopied(true)
                              window.setTimeout(() => setPasswordCopied(false), 1500)
                            },
                            () => toast({ title: "Copy failed", variant: "destructive" })
                          ),
                      },
                    ].map(({ label, icon: Icon, run }) => (
                      <button
                        key={label}
                        type="button"
                        title={label}
                        aria-label={label}
                        onClick={run}
                        className="rounded-md p-1.5 text-muted-foreground hover:bg-muted hover:text-foreground"
                      >
                        <Icon className="h-4 w-4" />
                      </button>
                    ))}
                  </div>
                </div>
              ) : (
                <div className="flex h-9 items-center justify-between gap-2 rounded-md border bg-muted/40 pl-3 pr-1 text-sm text-muted-foreground">
                  Not changed
                  <Button
                    id={FIELD_ID.password}
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-7"
                    onClick={() => {
                      set("password", generateStaffLoginPassword())
                      setChangePassword(true)
                    }}
                  >
                    Set a new one
                  </Button>
                </div>
              )}
              {isEditing && changePassword && (
                <button
                  type="button"
                  className="text-xs font-medium text-primary hover:underline"
                  onClick={() => {
                    set("password", "")
                    setChangePassword(false)
                  }}
                >
                  Keep the current password
                </button>
              )}
            </Field>
            <Field name="role" label="Role" required error={errors.role}>
              <OptionSelect
                name="role"
                value={form.role}
                options={roles}
                placeholder="Choose a role"
                error={errors.role}
                onChange={(v) => {
                  set("role", v)
                  if (v === "ADMIN") set("location", "")
                  else if (!form.location) set("location", saved.location)
                }}
              />
            </Field>
            {form.role === "ADMIN" ? (
              <div className="space-y-2">
                <Label>Location</Label>
                <p className="flex h-9 items-center rounded-md border bg-muted/40 px-3 text-sm text-muted-foreground">
                  All locations
                </p>
              </div>
            ) : (
              <Field
                name="location"
                label="Location"
                required
                error={errors.location}
                hint={locationLocked ? "You can only manage users of your own location." : undefined}
              >
                <OptionSelect
                  name="location"
                  value={form.location}
                  options={optionsWith(LOCATION_OPTIONS, "location", form.location)}
                  placeholder="Choose a location"
                  disabled={locationLocked}
                  error={errors.location}
                  onChange={(v) => set("location", v)}
                />
              </Field>
            )}
            {losesModules && (
              <p className="flex items-start gap-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-200 sm:col-span-2">
                <Info className="mt-0.5 h-4 w-4 shrink-0" />
                Changing the role removes the {user?.allowed_modules?.length} modules chosen for this user. The new role's
                normal pages are used instead.
              </p>
            )}
            {isEditing && (
              <div className="flex items-center justify-between gap-4 rounded-lg border p-3 sm:col-span-2">
                <div>
                  <Label htmlFor={FIELD_ID.is_active}>Account active</Label>
                  <p className="mt-1 text-xs text-muted-foreground">
                    {isSelf ? "You cannot switch off your own account." : "When off, this person cannot sign in."}
                  </p>
                </div>
                <Switch
                  id={FIELD_ID.is_active}
                  checked={form.is_active}
                  disabled={isSelf}
                  onCheckedChange={(v) => set("is_active", v)}
                />
              </div>
            )}
          </div>
        </SettingsSection>

        <SettingsSection icon={Phone} title="Contact">
          <div className={grid}>
            <Field name="email" label="Email" required={!isEditing} error={errors.email}>
              {text("email", { type: "email", autoComplete: "off", placeholder: "e.g. name@customs.gov.pk" })}
            </Field>
            <Field name="cell_no" label="Cell no" error={errors.cell_no}>
              {text("cell_no", { type: "tel", placeholder: "e.g. 0300-1234567" })}
            </Field>
            <Field name="office_phone_1" label="Office phone 1" error={errors.office_phone_1}>
              {text("office_phone_1", { type: "tel", placeholder: "e.g. 091-1234567" })}
            </Field>
            <Field name="office_phone_2" label="Office phone 2" error={errors.office_phone_2}>
              {text("office_phone_2", { type: "tel" })}
            </Field>
            <Field name="fax_no" label="Fax no" error={errors.fax_no}>
              {text("fax_no", { type: "tel" })}
            </Field>
          </div>
        </SettingsSection>

        <SettingsSection icon={Briefcase} title="Employment">
          <div className={grid}>
            <Field name="designation" label="Designation" error={errors.designation}>
              {text("designation", { placeholder: "e.g. Inspector" })}
            </Field>
            <Field name="employee_id" label="Employee ID" error={errors.employee_id}>
              {text("employee_id")}
            </Field>
            <Field name="collectorate" label="Collectorate" error={errors.collectorate}>
              <OptionSelect
                name="collectorate"
                value={form.collectorate}
                options={COLLECTORATE_OPTIONS}
                placeholder="Choose a collectorate"
                clearable
                onChange={(v) => set("collectorate", v)}
              />
            </Field>
            <Field name="we_boc_role" label="Role in WeBOC" error={errors.we_boc_role}>
              <OptionSelect
                name="we_boc_role"
                value={form.we_boc_role}
                options={WEBOC_ROLE_OPTIONS}
                placeholder="Choose a WeBOC role"
                clearable
                onChange={(v) => set("we_boc_role", v)}
              />
            </Field>
            <Field name="posting_date" label="Posting date" error={errors.posting_date}>
              {text("posting_date", { type: "date" })}
            </Field>
            <Field name="effective_date" label="Effective date" error={errors.effective_date}>
              {text("effective_date", { type: "date" })}
            </Field>
          </div>
        </SettingsSection>
      </div>

      <aside className="rounded-xl border bg-card p-5 shadow-sm lg:sticky lg:top-4">
        <div className="flex items-center gap-3">
          <StaffAvatar
            profileImage={user?.profile_image}
            fullName={name}
            className="h-14 w-14 shrink-0"
            fallbackClassName="bg-primary/10 text-lg font-semibold text-primary"
          />
          <div className="min-w-0">
            <p className="truncate font-semibold">{name}</p>
            <p className="truncate text-sm text-muted-foreground">{form.username ? `@${form.username}` : "No username yet"}</p>
          </div>
        </div>
        <div className="mt-5">
          <InfoRow label="Role">{form.role ? roleLabel(form.role) : "—"}</InfoRow>
          <InfoRow label="Location">{form.role === "ADMIN" ? "All locations" : locationLabel(form.location)}</InfoRow>
          <InfoRow label="Status">
            <StatusPill tone={form.is_active ? "green" : "gray"}>{form.is_active ? "Active" : "Inactive"}</StatusPill>
          </InfoRow>
        </div>
        {isEditing && (
          <p className="mt-4 text-xs text-muted-foreground" aria-live="polite">
            {changed ? `${changed} unsaved change${changed === 1 ? "" : "s"}` : "No changes yet"}
          </p>
        )}
        <div className="mt-3 space-y-2">
          <Button type="submit" className="w-full" disabled={saving || (isEditing && !changed)}>
            {saving ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Save className="mr-2 h-4 w-4" />}
            {saving ? "Saving…" : isEditing ? "Save changes" : "Create user"}
          </Button>
          <Button type="button" variant="outline" className="w-full" asChild>
            <Link to={user ? getUserDetailPath(user.id) : ROUTES.USER_ROLE_MANAGEMENT}>Cancel</Link>
          </Button>
          {user && canDeleteUser(user) && !isSelf && (
            <Button
              type="button"
              variant="ghost"
              className="w-full text-destructive hover:text-destructive"
              disabled={saving || deleting}
              onClick={() => setDeleteOpen(true)}
            >
              <Trash2 className="mr-2 h-4 w-4" />
              Delete user
            </Button>
          )}
        </div>
      </aside>

      {user && (
        <AlertDialog open={deleteOpen} onOpenChange={setDeleteOpen}>
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>Delete user?</AlertDialogTitle>
              <AlertDialogDescription>
                This removes access for <strong>{user.full_name?.trim() || user.username}</strong> (@{user.username}). They
                will not be able to sign in any more.
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel disabled={deleting}>Cancel</AlertDialogCancel>
              <AlertDialogAction
                className="bg-destructive text-white hover:bg-destructive/90"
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
      )}
    </form>
  )
}
