import { useEffect, useMemo, useState } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { ChevronLeft, ChevronRight, Loader2, Search, SlidersHorizontal, Trash2 } from "lucide-react"
import { useNavigate } from "react-router-dom"
import { SettingsLayout, StatusPill } from "@/components/settings/settings-ui"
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
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import {
  clearAllActivityLogs,
  deleteActivityLogs,
  fetchActivityLogs,
  type ActivityLogRecord,
} from "@/lib/logs-api"
import { getStoredUser } from "@/lib/auth"
import { normalizeRole } from "@/lib/role-access"
import { ACTIVITY_KINDS, describeActivity, type ActivityKind } from "@/lib/activity-label"
import { getActivityLogDetailPath } from "@/routes/config"

const ALL = "__all__"
const NO_FILTERS = {
  username: "",
  ipAddress: "",
  country: "",
  city: "",
  device: "",
  os: "",
  browser: "",
  action: "",
  dateFrom: "",
  dateTo: "",
}
const MORE_FILTERS = [
  ["username", "User"],
  ["ipAddress", "IP address"],
  ["country", "Country"],
  ["city", "City"],
  ["device", "Device"],
  ["os", "Operating system"],
  ["browser", "Browser"],
  ["action", "Action"],
] as const

const PAGE_SIZE_OPTIONS = [20, 50, 100] as const
const DEFAULT_PAGE_SIZE = 20

function formatTime(s: string | null | undefined) {
  if (!s) return "—"
  try {
    return new Date(s).toLocaleString(undefined, { dateStyle: "short", timeStyle: "medium" })
  } catch {
    return s
  }
}

function cell(value: string | null | undefined) {
  return value ?? "—"
}

export default function ActivityLogsPage() {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const user = getStoredUser()
  const isAdmin = normalizeRole(user?.role) === "ADMIN"
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState<number>(DEFAULT_PAGE_SIZE)
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set())
  const [deleting, setDeleting] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)
  const [actionMsg, setActionMsg] = useState<string | null>(null)
  const [filters, setFilters] = useState(NO_FILTERS)
  const [search, setSearch] = useState("")
  const [kind, setKind] = useState<string>(ALL)
  const [showMore, setShowMore] = useState(false)
  const [confirm, setConfirm] = useState<"selected" | "all" | null>(null)

  const toggleSelect = (id: number) => {
    setSelectedIds((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const handlePageSizeChange = (value: string) => {
    const next = Number(value) as (typeof PAGE_SIZE_OPTIONS)[number]
    setPageSize(next)
    setPage(1)
  }

  const { data, isLoading, isError, error } = useQuery({
    queryKey: ["activity-logs", "all"],
    queryFn: () => fetchActivityLogs({ page: 1, page_size: 1000 }),
  })

  const logs = useMemo(() => {
    const allLogs = data?.results ?? []
    const contains = (value: string | null | undefined, query: string) =>
      (value ?? "").toLowerCase().includes(query.toLowerCase())
    const q = search.trim().toLowerCase()
    return allLogs.filter((log) => {
      const what = describeActivity(log.action)
      if (kind !== ALL && what.kind !== kind) return false
      if (
        q &&
        ![log.username, log.ip_address, log.city, log.device, log.os, log.browser, log.action, what.label].some((v) =>
          contains(v, q)
        )
      )
        return false
      if (!contains(log.username, filters.username)) return false
      if (!contains(log.ip_address, filters.ipAddress)) return false
      if (!contains(log.country, filters.country)) return false
      if (!contains(log.city, filters.city)) return false
      if (!contains(log.device, filters.device)) return false
      if (!contains(log.os, filters.os)) return false
      if (!contains(log.browser, filters.browser)) return false
      if (!contains(log.action, filters.action)) return false
      const logDate = new Date(log.time)
      if (filters.dateFrom) {
        const fromDate = new Date(`${filters.dateFrom}T00:00:00`)
        if (!Number.isNaN(logDate.getTime()) && logDate < fromDate) return false
      }
      if (filters.dateTo) {
        const toDate = new Date(`${filters.dateTo}T23:59:59`)
        if (!Number.isNaN(logDate.getTime()) && logDate > toDate) return false
      }
      return true
    })
  }, [data?.results, filters, search, kind])

  useEffect(() => {
    setPage(1)
  }, [filters, search, kind])

  const count = logs.length
  const loaded = data?.results.length ?? 0
  const filtering = Boolean(search.trim()) || kind !== ALL || Object.values(filters).some(Boolean)
  const moreCount = MORE_FILTERS.filter(([key]) => filters[key]).length
  const pagedLogs = logs.slice((page - 1) * pageSize, page * pageSize)
  const hasNext = page * pageSize < count
  const hasPrev = page > 1
  const from = count === 0 ? 0 : (page - 1) * pageSize + 1
  const to = Math.min(page * pageSize, count)
  const allPageSelected =
    pagedLogs.length > 0 && pagedLogs.every((log) => selectedIds.has(log.id))

  const openLogDetail = (log: ActivityLogRecord) => {
    const sp = new URLSearchParams()
    if (log.username) sp.set("username", log.username)
    const qs = sp.toString()
    navigate(qs ? `${getActivityLogDetailPath(log.id)}?${qs}` : getActivityLogDetailPath(log.id))
  }

  const refreshLogs = async () => {
    await queryClient.invalidateQueries({ queryKey: ["activity-logs"] })
    setSelectedIds(new Set())
  }

  const onDeleteSelected = async () => {
    if (!isAdmin || selectedIds.size === 0) return
    setDeleting(true)
    setActionError(null)
    setActionMsg(null)
    try {
      const result = await deleteActivityLogs([...selectedIds])
      setActionMsg(`Deleted ${result.deleted} log${result.deleted === 1 ? "" : "s"}.`)
      await refreshLogs()
    } catch (e) {
      setActionError(e instanceof Error ? e.message : "Delete failed")
    } finally {
      setDeleting(false)
    }
  }

  const onClearAll = async () => {
    if (!isAdmin) return
    setDeleting(true)
    setActionError(null)
    setActionMsg(null)
    try {
      const result = await clearAllActivityLogs()
      setActionMsg(`Cleared ${result.deleted} log${result.deleted === 1 ? "" : "s"}.`)
      await refreshLogs()
    } catch (e) {
      setActionError(e instanceof Error ? e.message : "Clear failed")
    } finally {
      setDeleting(false)
    }
  }

  return (
    <SettingsLayout
      title="Logs"
      description="Who did what, from where and when. Newest first."
      actions={
        isAdmin ? (
          <>
            {selectedIds.size > 0 && (
              <Button type="button" variant="destructive" disabled={deleting} onClick={() => setConfirm("selected")}>
                <Trash2 className="mr-1.5 h-4 w-4" />
                Delete selected ({selectedIds.size})
              </Button>
            )}
            <Button
              type="button"
              variant="outline"
              className="text-destructive hover:text-destructive"
              disabled={deleting || !loaded}
              onClick={() => setConfirm("all")}
            >
              {deleting ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <Trash2 className="mr-1.5 h-4 w-4" />}
              Clear all logs
            </Button>
          </>
        ) : undefined
      }
    >
      {actionError && (
        <div className="mb-4 rounded-lg border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm text-destructive">
          {actionError}
        </div>
      )}
      {actionMsg && (
        <div className="mb-4 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
          {actionMsg}
        </div>
      )}

      <div className="overflow-hidden rounded-xl border bg-card shadow-sm">
        <div className="space-y-3 border-b p-4">
          <div className="flex flex-wrap items-center gap-3">
            <div className="relative min-w-[220px] flex-1">
              <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
              <Input
                className="pl-9"
                placeholder="Search user, action, IP, device…"
                aria-label="Search logs"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
              />
            </div>
            <Select value={kind} onValueChange={setKind}>
              <SelectTrigger className="w-[170px]" aria-label="Type">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={ALL}>All activity</SelectItem>
                {(Object.keys(ACTIVITY_KINDS) as ActivityKind[]).map((k) => (
                  <SelectItem key={k} value={k}>
                    {ACTIVITY_KINDS[k].label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <div className="flex items-center gap-2 text-sm text-muted-foreground">
              <Input
                type="date"
                aria-label="From date"
                className="w-[150px]"
                value={filters.dateFrom}
                onChange={(e) => setFilters((prev) => ({ ...prev, dateFrom: e.target.value }))}
              />
              to
              <Input
                type="date"
                aria-label="To date"
                className="w-[150px]"
                value={filters.dateTo}
                onChange={(e) => setFilters((prev) => ({ ...prev, dateTo: e.target.value }))}
              />
            </div>
            <Button type="button" variant="outline" onClick={() => setShowMore((v) => !v)} aria-expanded={showMore}>
              <SlidersHorizontal className="mr-1.5 h-4 w-4" />
              More filters{moreCount ? ` (${moreCount})` : ""}
            </Button>
            {filtering && (
              <Button
                type="button"
                variant="ghost"
                onClick={() => {
                  setFilters(NO_FILTERS)
                  setSearch("")
                  setKind(ALL)
                }}
              >
                Clear
              </Button>
            )}
          </div>
          {showMore && (
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              {MORE_FILTERS.map(([key, label]) => (
                <Input
                  key={key}
                  placeholder={label}
                  aria-label={label}
                  value={filters[key]}
                  onChange={(e) => setFilters((prev) => ({ ...prev, [key]: e.target.value }))}
                />
              ))}
            </div>
          )}
        </div>

        {isLoading && (
          <div className="flex justify-center py-12">
            <Loader2 className="h-8 w-8 animate-spin text-primary" />
          </div>
        )}
        {isError && (
          <p className="px-4 py-6 text-sm text-destructive">
            {error instanceof Error ? error.message : "Failed to load logs"}
          </p>
        )}
        {!isLoading && !isError && (
          <>
            <Table>
              <TableHeader>
                <TableRow className="bg-muted/40 hover:bg-muted/40">
                  {isAdmin && (
                    <TableHead className="w-10 pl-4">
                      <Checkbox
                        checked={allPageSelected}
                        onCheckedChange={(checked) => {
                          setSelectedIds((prev) => {
                            const next = new Set(prev)
                            for (const log of pagedLogs) {
                              if (checked) next.add(log.id)
                              else next.delete(log.id)
                            }
                            return next
                          })
                        }}
                        aria-label="Select all on page"
                      />
                    </TableHead>
                  )}
                  <TableHead className={isAdmin ? undefined : "pl-4"}>User</TableHead>
                  <TableHead>Activity</TableHead>
                  <TableHead>From</TableHead>
                  <TableHead>Device</TableHead>
                  <TableHead className="pr-4">Time</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {pagedLogs.length === 0 ? (
                  <TableRow>
                    <TableCell colSpan={isAdmin ? 6 : 5} className="py-10 text-center text-muted-foreground">
                      {filtering ? "No logs match these filters." : "No logs yet."}
                    </TableCell>
                  </TableRow>
                ) : (
                  pagedLogs.map((log) => {
                    const what = describeActivity(log.action)
                    return (
                      <TableRow
                        key={log.id}
                        className="cursor-pointer"
                        onClick={() => openLogDetail(log)}
                        onKeyDown={(e) => {
                          if (e.target === e.currentTarget && e.key === "Enter") openLogDetail(log)
                        }}
                        tabIndex={0}
                        aria-label={`Open details for log ${log.id}`}
                      >
                        {isAdmin && (
                          <TableCell className="w-10 pl-4" onClick={(e) => e.stopPropagation()}>
                            <Checkbox
                              checked={selectedIds.has(log.id)}
                              onCheckedChange={() => toggleSelect(log.id)}
                              aria-label={`Select log ${log.id}`}
                            />
                          </TableCell>
                        )}
                        <TableCell className={isAdmin ? "font-medium" : "pl-4 font-medium"}>
                          {log.username || <span className="font-normal text-muted-foreground">Unknown</span>}
                        </TableCell>
                        <TableCell className="max-w-[340px]">
                          <StatusPill tone={ACTIVITY_KINDS[what.kind].tone}>{what.label}</StatusPill>
                          {what.detail && (
                            <p className="mt-1 truncate font-mono text-xs text-muted-foreground" title={log.action}>
                              {what.detail}
                            </p>
                          )}
                        </TableCell>
                        <TableCell>
                          {cell(log.ip_address)}
                          <p className="text-xs text-muted-foreground">
                            {[log.city, log.country].filter(Boolean).join(", ")}
                          </p>
                        </TableCell>
                        <TableCell>
                          {cell(log.browser)}
                          <p className="text-xs text-muted-foreground">
                            {[log.device, log.os].filter(Boolean).join(" · ")}
                          </p>
                        </TableCell>
                        <TableCell className="whitespace-nowrap pr-4 text-muted-foreground">{formatTime(log.time)}</TableCell>
                      </TableRow>
                    )
                  })
                )}
              </TableBody>
            </Table>
            <div className="flex flex-wrap items-center justify-between gap-4 border-t px-4 py-3">
              <div className="flex flex-wrap items-center gap-4 text-sm text-muted-foreground">
                <span>
                  Showing {from}–{to} of {count}
                  {data && data.count > loaded ? ` (newest ${loaded.toLocaleString()} of ${data.count.toLocaleString()} logs)` : ""}
                </span>
                <span className="flex items-center gap-2">
                  Rows per page
                  <Select value={String(pageSize)} onValueChange={handlePageSizeChange}>
                    <SelectTrigger className="w-[72px]" size="sm" aria-label="Rows per page">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {PAGE_SIZE_OPTIONS.map((size) => (
                        <SelectItem key={size} value={String(size)}>
                          {size}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </span>
              </div>
              <div className="flex gap-2">
                <Button variant="outline" size="sm" onClick={() => setPage((p) => Math.max(1, p - 1))} disabled={!hasPrev}>
                  <ChevronLeft className="h-4 w-4" />
                  Previous
                </Button>
                <Button variant="outline" size="sm" onClick={() => setPage((p) => p + 1)} disabled={!hasNext}>
                  Next
                  <ChevronRight className="h-4 w-4" />
                </Button>
              </div>
            </div>
          </>
        )}
      </div>

      <AlertDialog open={confirm !== null} onOpenChange={(open) => !open && setConfirm(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {confirm === "all"
                ? "Delete ALL activity logs?"
                : `Delete ${selectedIds.size} selected log${selectedIds.size === 1 ? "" : "s"}?`}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {confirm === "all"
                ? "Every log is removed, not only the ones shown here, including the sign-in history of all users. This cannot be undone."
                : "This cannot be undone."}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-white hover:bg-destructive/90"
              onClick={() => void (confirm === "all" ? onClearAll() : onDeleteSelected())}
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </SettingsLayout>
  )
}
