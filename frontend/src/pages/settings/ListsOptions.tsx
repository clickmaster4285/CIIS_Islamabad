import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import {
  ArrowDown,
  ArrowRightFromLine,
  ArrowRightToLine,
  ArrowUp,
  BadgeCheck,
  ChevronLeft,
  ChevronRight,
  ChevronsUpDown,
  Info,
  Loader2,
  MapPin,
  Pencil,
  Plus,
  Search,
  SearchX,
  Trash2,
  UserCog,
  X,
  type LucideIcon,
} from "lucide-react"
import { LoadState, SettingsLayout, StatusPill } from "@/components/settings/settings-ui"
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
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
import { Switch } from "@/components/ui/switch"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { useToast } from "@/hooks/use-toast"
import {
  addListOption,
  changeListOption,
  deleteListOption,
  fetchManagedLists,
  refreshLists,
  type ListKind,
  type ManagedOption,
} from "@/lib/lists"
import { cn } from "@/lib/utils"
import { getSidebarModuleCatalog } from "@/routes/config"

type ListInfo = {
  kind: ListKind
  title: string
  one: string
  help: string
  example: string
  icon: LucideIcon
  /** Longest code; only roles and locations have a separate code. */
  codeMax?: number
}

const LISTS: ListInfo[] = [
  {
    kind: "role",
    title: "Roles",
    one: "role",
    help: "Offered when you add or edit a user or an employee's login.",
    example: "Tax Officer",
    icon: UserCog,
    codeMax: 30,
  },
  {
    kind: "location",
    title: "Locations",
    one: "location",
    help: "Stations and offices a user, warehouse or camera can belong to.",
    example: "Swat",
    icon: MapPin,
    codeMax: 20,
  },
  {
    kind: "transfer_from",
    title: "Transferred From",
    one: "office",
    help: "Offered as “Transferred From” on the employee form.",
    example: "ASD, Swat",
    icon: ArrowRightFromLine,
  },
  {
    kind: "transfer_to",
    title: "Transferred To",
    one: "office",
    help: "Offered as “Transferred To” and “Current Place of Posting” on the employee form.",
    example: "ASD, Swat",
    icon: ArrowRightToLine,
  },
  {
    kind: "bps",
    title: "BPS",
    one: "pay scale",
    help: "Basic pay scales on the employee form.",
    example: "BPS-23",
    icon: BadgeCheck,
  },
]

type Filter = "all" | "on" | "off" | "unused"
const FILTERS: { key: Filter; label: string; test: (o: ManagedOption) => boolean }[] = [
  { key: "all", label: "All", test: () => true },
  { key: "on", label: "Offered", test: (o) => o.is_active },
  { key: "off", label: "Switched off", test: (o) => !o.is_active },
  { key: "unused", label: "Not in use", test: (o) => o.used_by === 0 },
]

type SortBy = "label" | "used_by"
type Sort = { by: SortBy; desc: boolean } | null // null = the order of the forms

const PAGE_SIZE = 25
/** A list only a little longer than a page is shown whole, not with a tiny second page. */
const pageSizeFor = (total: number) => (total <= PAGE_SIZE + 10 ? Math.max(total, 1) : PAGE_SIZE)

const QUERY_KEY = ["managed-lists"]
const toCode = (name: string, max: number) =>
  name
    .toUpperCase()
    .replace(/[^A-Z0-9]+/g, "_")
    .slice(0, max)
    .replace(/^_+|_+$/g, "")

const otherTransferList = (kind: ListKind): ListKind | null =>
  kind === "transfer_from" ? "transfer_to" : kind === "transfer_to" ? "transfer_from" : null

export default function ListsOptionsPage() {
  const { toast } = useToast()
  const queryClient = useQueryClient()
  const [kind, setKind] = useState<ListKind>("role")
  const [search, setSearch] = useState("")
  const [filter, setFilter] = useState<Filter>("all")
  const [sort, setSort] = useState<Sort>(null)
  const [page, setPage] = useState(0)
  const panelRef = useRef<HTMLElement>(null)
  const [editing, setEditing] = useState<ManagedOption | "new" | null>(null)
  const [deleting, setDeleting] = useState<ManagedOption | null>(null)
  const [busyId, setBusyId] = useState<number | null>(null)

  const { data, isLoading, error } = useQuery({ queryKey: QUERY_KEY, queryFn: fetchManagedLists })
  const options = data?.options ?? []
  const editable = data?.editable ?? false
  const list = LISTS.find((l) => l.kind === kind) ?? LISTS[0]

  const q = search.trim().toLowerCase()
  const inList = options.filter((o) => o.kind === kind)
  const found = inList.filter((o) => !q || o.label.toLowerCase().includes(q) || o.value.toLowerCase().includes(q))
  const rows = found.filter(FILTERS.find((f) => f.key === filter)?.test ?? (() => true))
  if (sort) {
    rows.sort((a, b) => {
      const byName = a.label.localeCompare(b.label, undefined, { numeric: true, sensitivity: "base" })
      const order = sort.by === "label" ? byName : a.used_by - b.used_by || byName
      return sort.desc ? -order : order
    })
  }
  const pageSize = pageSizeFor(rows.length)
  const pageCount = Math.max(1, Math.ceil(rows.length / pageSize))
  const current = Math.min(page, pageCount - 1) // the last page can disappear after a delete
  const shown = rows.slice(current * pageSize, (current + 1) * pageSize)
  const person = list.codeMax ? "user" : "employee"
  const moduleLabels = new Map(getSidebarModuleCatalog().map((m) => [m.key, m.label]))

  const showAll = () => {
    setSearch("")
    setFilter("all")
    setPage(0)
  }
  const openList = (next: ListKind) => {
    setKind(next)
    setSort(null)
    showAll()
  }
  const goTo = (next: number) => {
    setPage(next)
    panelRef.current?.scrollIntoView({ block: "start" })
  }
  /** Each click: usual direction, then reversed, then back to the order of the forms. */
  const toggleSort = (by: SortBy) => {
    const first = by === "used_by" // most used first
    setSort((s) => (s?.by !== by ? { by, desc: first } : s.desc === first ? { by, desc: !first } : null))
    setPage(0)
  }

  const reload = () => Promise.all([queryClient.invalidateQueries({ queryKey: QUERY_KEY }), refreshLists()])

  /** Runs one change, shows its result and reloads the lists everywhere. */
  const run = async (option: ManagedOption, action: () => Promise<unknown>, done: string) => {
    setBusyId(option.id)
    try {
      await action()
      toast({ title: done })
    } catch (e) {
      toast({
        title: `${option.label} was not changed`,
        description: e instanceof Error ? e.message : undefined,
        variant: "destructive",
      })
    }
    await reload()
    setBusyId(null)
  }

  return (
    <SettingsLayout
      title="Lists & Options"
      description="The choices offered in every form of the system. A change here applies everywhere at once."
    >
      {!data ? (
        <LoadState loading={isLoading} error={error} />
      ) : (
        <div className="space-y-4">
          {!editable && (
            <p className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-900">
              These lists are managed at the head office and copied to this server.
            </p>
          )}
          <div className="grid items-start gap-4 lg:grid-cols-[260px_minmax(0,1fr)] lg:gap-6">
            <div
              role="group"
              aria-label="Lists"
              className="flex min-w-0 gap-1 overflow-x-auto rounded-xl border bg-card p-2 shadow-sm lg:flex-col"
            >
              {LISTS.map(({ kind: k, title, icon: Icon }) => {
                const entries = options.filter((o) => o.kind === k)
                const off = entries.filter((o) => !o.is_active).length
                const selected = k === kind
                return (
                  <button
                    key={k}
                    type="button"
                    aria-pressed={selected}
                    onClick={() => openList(k)}
                    className={cn(
                      "flex shrink-0 items-center gap-3 rounded-lg px-3 py-2 text-left outline-none transition-colors focus-visible:ring-2 focus-visible:ring-ring",
                      selected ? "bg-primary/10 text-primary" : "hover:bg-muted"
                    )}
                  >
                    <Icon className={cn("h-4 w-4 shrink-0", !selected && "text-muted-foreground")} />
                    <span className="min-w-0">
                      <span className="block whitespace-nowrap text-sm font-medium">{title}</span>
                      <span className="block whitespace-nowrap text-xs text-muted-foreground">
                        {entries.length - off} offered{off > 0 && ` · ${off} off`}
                      </span>
                    </span>
                  </button>
                )
              })}
            </div>

            <section
              ref={panelRef}
              aria-labelledby="list-title"
              className="min-w-0 scroll-mt-20 overflow-hidden rounded-xl border bg-card shadow-sm"
            >
              <div className="flex items-start justify-between gap-4 px-4 pb-4 pt-5 sm:px-5">
                <div className="min-w-0">
                  <h2 id="list-title" className="font-semibold leading-tight">
                    {list.title}
                  </h2>
                  <p className="mt-1 text-sm text-muted-foreground">{list.help}</p>
                </div>
                {editable && (
                  <Button className="shrink-0" onClick={() => setEditing("new")}>
                    <Plus className="h-4 w-4" />
                    Add {list.one}
                  </Button>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-3 border-b px-4 pb-4 sm:px-5">
                <div className="relative w-full sm:w-64">
                  <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
                  <Input
                    aria-label={`Search ${list.title}`}
                    placeholder={list.codeMax ? "Search name or code" : "Search by name"}
                    className="px-9"
                    value={search}
                    onChange={(e) => {
                      setSearch(e.target.value)
                      setPage(0)
                    }}
                  />
                  {search && (
                    <button
                      type="button"
                      aria-label="Clear search"
                      onClick={() => {
                        setSearch("")
                        setPage(0)
                      }}
                      className="absolute right-2 top-1/2 -translate-y-1/2 rounded p-1 text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      <X className="h-4 w-4" />
                    </button>
                  )}
                </div>
                <div role="group" aria-label="Show" className="flex max-w-full gap-1 overflow-x-auto rounded-lg bg-muted p-1">
                  {FILTERS.map((f) => (
                    <button
                      key={f.key}
                      type="button"
                      aria-pressed={filter === f.key}
                      onClick={() => {
                        setFilter(f.key)
                        setPage(0)
                      }}
                      className={cn(
                        "whitespace-nowrap rounded-md px-2.5 py-1 text-sm outline-none transition-colors focus-visible:ring-2 focus-visible:ring-ring",
                        filter === f.key
                          ? "bg-card font-medium text-foreground shadow-sm"
                          : "text-muted-foreground hover:text-foreground"
                      )}
                    >
                      {f.label} <span className="tabular-nums text-muted-foreground">{found.filter(f.test).length}</span>
                    </button>
                  ))}
                </div>
              </div>

              {rows.length === 0 ? (
                <div className="flex flex-col items-center gap-3 px-4 py-16 text-center">
                  <SearchX className="h-8 w-8 text-muted-foreground/60" />
                  <p className="text-sm text-muted-foreground">
                    {q
                      ? `Nothing matches “${search.trim()}”${filter === "all" ? "" : " with this filter"}.`
                      : inList.length
                        ? "No entries with this filter."
                        : "This list is empty."}
                  </p>
                  {inList.length > 0 && (
                    <Button variant="outline" size="sm" onClick={showAll}>
                      Show all {inList.length}
                    </Button>
                  )}
                </div>
              ) : (
                <Table>
                  <TableHeader className="bg-muted/50">
                    <TableRow className="hover:bg-transparent">
                      <SortHead by="label" sort={sort} onSort={toggleSort} className="pl-4 sm:pl-5">
                        Name
                      </SortHead>
                      <SortHead by="used_by" sort={sort} onSort={toggleSort} className="hidden w-36 sm:table-cell">
                        Used by
                      </SortHead>
                      <TableHead className="w-20 text-xs text-muted-foreground">Offered</TableHead>
                      {editable && (
                        <TableHead className="w-24 pr-4 sm:pr-5">
                          <span className="sr-only">Actions</span>
                        </TableHead>
                      )}
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {shown.map((o) => {
                      const usedBy = o.used_by ? `${o.used_by} ${person}${o.used_by === 1 ? "" : "s"}` : ""
                      const locked = o.kind === "role" && o.value === "ADMIN"
                      return (
                        <TableRow key={o.id}>
                          <TableCell className="whitespace-normal py-2.5 pl-4 sm:pl-5">
                            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                              <span className={cn("font-medium", !o.is_active && "text-muted-foreground")}>
                                <Highlight text={o.label} query={q} />
                              </span>
                              {list.codeMax && !o.is_builtin && <StatusPill tone="blue">Added by you</StatusPill>}
                            </div>
                            {list.codeMax && (
                              <p className="text-xs text-muted-foreground">
                                <Highlight text={o.value} query={q} />
                              </p>
                            )}
                            {usedBy && <p className="text-xs text-muted-foreground sm:hidden">Used by {usedBy}</p>}
                            {o.kind === "role" && !o.is_builtin && (
                              <p className="mt-1 text-xs text-muted-foreground">
                                {o.modules.length
                                  ? `Opens: ${o.modules.map((m) => moduleLabels.get(m) ?? m).join(", ")}`
                                  : "Opens no modules yet"}
                              </p>
                            )}
                          </TableCell>
                          <TableCell className="hidden tabular-nums sm:table-cell">
                            {usedBy || <span className="text-muted-foreground">Not in use</span>}
                          </TableCell>
                          <TableCell>
                            <span
                              className="inline-flex align-middle"
                              title={locked ? "The Super Admin role cannot be switched off" : undefined}
                            >
                              <Switch
                                checked={o.is_active}
                                disabled={!editable || busyId === o.id || locked}
                                aria-label={`Offer ${o.label} in forms`}
                                onCheckedChange={(on) =>
                                  void run(
                                    o,
                                    () => changeListOption(o.id, { is_active: on }),
                                    on ? `${o.label} is offered again` : `${o.label} is no longer offered`
                                  )
                                }
                              />
                            </span>
                          </TableCell>
                          {editable && (
                            <TableCell className="py-1.5 pr-4 sm:pr-5">
                              <div className="flex justify-end gap-1">
                                {!o.is_builtin && (
                                  <span title={o.used_by > 0 ? "In use: switch it off instead" : "Delete"}>
                                    <Button
                                      variant="ghost"
                                      size="icon"
                                      className="text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
                                      aria-label={`Delete ${o.label}`}
                                      disabled={o.used_by > 0 || busyId === o.id}
                                      onClick={() => setDeleting(o)}
                                    >
                                      <Trash2 className="h-4 w-4" />
                                    </Button>
                                  </span>
                                )}
                                <Button
                                  variant="ghost"
                                  size="icon"
                                  className="text-muted-foreground hover:text-foreground"
                                  aria-label={`Edit ${o.label}`}
                                  title="Edit"
                                  onClick={() => setEditing(o)}
                                >
                                  <Pencil className="h-4 w-4" />
                                </Button>
                              </div>
                            </TableCell>
                          )}
                        </TableRow>
                      )
                    })}
                  </TableBody>
                </Table>
              )}

              {pageCount > 1 && (
                <div className="flex items-center justify-between gap-3 border-t px-4 py-3 sm:px-5">
                  <p className="text-sm tabular-nums text-muted-foreground" aria-live="polite">
                    {current * pageSize + 1}–{current * pageSize + shown.length} of {rows.length}
                  </p>
                  <div className="flex items-center gap-2">
                    <Button variant="outline" size="sm" disabled={current === 0} onClick={() => goTo(current - 1)}>
                      <ChevronLeft className="h-4 w-4" />
                      Previous
                    </Button>
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={current === pageCount - 1}
                      onClick={() => goTo(current + 1)}
                    >
                      Next
                      <ChevronRight className="h-4 w-4" />
                    </Button>
                  </div>
                </div>
              )}
              <p className="flex items-start gap-2 border-t bg-muted/30 px-4 py-3 text-xs text-muted-foreground sm:px-5">
                <Info className="mt-px h-3.5 w-3.5 shrink-0" />
                An entry that is switched off is no longer offered in forms, but records that already have it keep it.
              </p>
            </section>
          </div>
        </div>
      )}

      <OptionDialog
        key={editing === "new" ? `new-${kind}` : (editing?.id ?? "closed")}
        list={list}
        option={editing}
        onClose={() => setEditing(null)}
        onSaved={reload}
      />

      <AlertDialog open={Boolean(deleting)} onOpenChange={(open) => !open && setDeleting(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete {deleting?.label}?</AlertDialogTitle>
            <AlertDialogDescription>
              It is removed from the list for good. No saved record uses it.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <Button
              variant="destructive"
              onClick={() => {
                const target = deleting
                setDeleting(null)
                if (target) void run(target, () => deleteListOption(target.id), `${target.label} was deleted`)
              }}
            >
              Delete
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </SettingsLayout>
  )
}

function SortHead({
  by,
  sort,
  onSort,
  className,
  children,
}: {
  by: SortBy
  sort: Sort
  onSort: (by: SortBy) => void
  className?: string
  children: ReactNode
}) {
  const active = sort?.by === by
  const Icon = !active ? ChevronsUpDown : sort.desc ? ArrowDown : ArrowUp
  return (
    <TableHead className={className} aria-sort={!active ? "none" : sort.desc ? "descending" : "ascending"}>
      <button
        type="button"
        onClick={() => onSort(by)}
        className={cn(
          "-mx-1 inline-flex items-center gap-1 rounded px-1 text-xs outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring",
          active ? "text-foreground" : "text-muted-foreground"
        )}
      >
        {children}
        <Icon className="h-3.5 w-3.5" />
      </button>
    </TableHead>
  )
}

/** Marks the part of the text that matches the search. */
function Highlight({ text, query }: { text: string; query: string }) {
  const at = query ? text.toLowerCase().indexOf(query) : -1
  if (at < 0) return <>{text}</>
  const end = at + query.length
  return (
    <>
      {text.slice(0, at)}
      <mark className="rounded-sm bg-primary/15 text-inherit">{text.slice(at, end)}</mark>
      {text.slice(end)}
    </>
  )
}

function OptionDialog({
  list,
  option,
  onClose,
  onSaved,
}: {
  list: ListInfo
  option: ManagedOption | "new" | null
  onClose: () => void
  onSaved: () => Promise<unknown>
}) {
  const { toast } = useToast()
  const saved = option && option !== "new" ? option : null
  const [label, setLabel] = useState(saved?.label ?? "")
  const [code, setCode] = useState<string | null>(null) // null = follows the name
  const [modules, setModules] = useState<string[]>(saved?.modules ?? [])
  const [both, setBoth] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState("")

  useEffect(() => setError(""), [label, code])

  const isNew = option === "new"
  const other = otherTransferList(list.kind)
  const max = list.codeMax ?? 0
  const codeValue = code ?? toCode(label, max)
  const picksModules = list.kind === "role" && !saved?.is_builtin

  const catalog = getSidebarModuleCatalog()
  const allPicked = catalog.every((m) => modules.includes(m.key))

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (!label.trim()) return setError("Enter a name.")
    setSaving(true)
    setError("")
    try {
      if (saved) {
        await changeListOption(saved.id, { label: label.trim(), ...(picksModules ? { modules } : {}) })
        toast({ title: `${label.trim()} was saved` })
      } else {
        await addListOption({
          kind: list.kind,
          label: label.trim(),
          ...(max ? { code: codeValue } : {}),
          ...(picksModules ? { modules } : {}),
        })
        let note: string | undefined
        if (other && both) {
          // The first list is saved already; an entry the other list has too is fine.
          note = await addListOption({ kind: other, label: label.trim() }).then(
            () => "Added to both transfer lists.",
            (err: Error) => `Added to this list only: ${err.message}`
          )
        }
        toast({ title: `${label.trim()} was added`, description: note })
      }
      await onSaved()
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : "The change could not be saved.")
    } finally {
      setSaving(false)
    }
  }

  return (
    <Dialog open={Boolean(option)} onOpenChange={(open) => !open && !saving && onClose()}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-lg">
        <form onSubmit={(e) => void submit(e)} className="space-y-4">
          <DialogHeader>
            <DialogTitle>{isNew ? `Add ${list.one}` : `Edit ${list.one}`}</DialogTitle>
            <DialogDescription>{list.help}</DialogDescription>
          </DialogHeader>

          <div className="space-y-2">
            <Label htmlFor="option-name">Name</Label>
            <Input
              id="option-name"
              autoFocus
              value={label}
              placeholder={`e.g. ${list.example}`}
              onChange={(e) => setLabel(e.target.value)}
              aria-invalid={Boolean(error)}
              aria-describedby={error ? "option-error" : undefined}
            />
            {saved && other && saved.used_by > 0 && label.trim() !== saved.label && (
              <p className="text-xs text-muted-foreground">
                The new name is also written on the {saved.used_by} employee{saved.used_by === 1 ? "" : "s"} who have it.
              </p>
            )}
          </div>

          {max > 0 && (
            <div className="space-y-2">
              <Label htmlFor="option-code">Code</Label>
              <Input
                id="option-code"
                className="font-mono"
                value={saved ? saved.value : codeValue}
                disabled={Boolean(saved)}
                maxLength={max}
                onChange={(e) => setCode(e.target.value.toUpperCase().replace(/[^A-Z0-9_]/g, "_"))}
              />
              <p className="text-xs text-muted-foreground">
                {saved ? "The code cannot be changed." : "The system stores this code. It cannot be changed later."}
              </p>
            </div>
          )}

          {picksModules && (
            <fieldset className="space-y-2">
              <legend className="text-sm font-medium">What this role can open</legend>
              <p className="text-xs text-muted-foreground">
                Every user with this role gets these modules. You can still change them for one person in Users &amp; Roles.
              </p>
              <div className="flex items-center justify-between text-xs text-muted-foreground">
                <span aria-live="polite">
                  {modules.length} of {catalog.length} selected
                </span>
                <button
                  type="button"
                  className="rounded px-1 font-medium text-primary outline-none hover:underline focus-visible:ring-2 focus-visible:ring-ring"
                  onClick={() => setModules(allPicked ? [] : catalog.map((m) => m.key))}
                >
                  {allPicked ? "Clear all" : "Select all"}
                </button>
              </div>
              <div className="grid max-h-60 gap-1 overflow-y-auto rounded-lg border p-2 sm:grid-cols-2">
                {catalog.map((m) => (
                  <label
                    key={m.key}
                    className="flex cursor-pointer items-center gap-2 rounded-md px-2 py-1.5 text-sm hover:bg-muted"
                  >
                    <Checkbox
                      checked={modules.includes(m.key)}
                      onCheckedChange={(on) =>
                        setModules((prev) => (on ? [...prev, m.key] : prev.filter((k) => k !== m.key)))
                      }
                    />
                    {m.label}
                  </label>
                ))}
              </div>
            </fieldset>
          )}

          {isNew && other && (
            <label className="flex cursor-pointer items-center gap-2 text-sm">
              <Checkbox checked={both} onCheckedChange={(on) => setBoth(Boolean(on))} />
              Also add to “{LISTS.find((l) => l.kind === other)?.title}”
            </label>
          )}

          {error && (
            <p id="option-error" role="alert" className="text-sm text-destructive">
              {error}
            </p>
          )}

          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose} disabled={saving}>
              Cancel
            </Button>
            <Button type="submit" disabled={saving}>
              {saving && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
              {isNew ? "Add" : "Save"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
