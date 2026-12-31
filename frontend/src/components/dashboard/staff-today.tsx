import { useNavigate, Link } from "react-router-dom"
import { useQuery } from "@tanstack/react-query"
import { Loader2 } from "lucide-react"
import { StaffAvatar } from "@/components/hr/staff-avatar"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { fetchAttendance } from "@/lib/attendance-api"
import { ROUTES, getEmployeeDetailPath } from "@/routes/config"

const ROWS = 10
const STATUS: Record<string, { label: string; className: string }> = {
  present: { label: "On time", className: "bg-green-50 text-[#00A63E]" },
  late: { label: "Late", className: "bg-orange-50 text-[#F54900]" },
  half_day: { label: "Half day", className: "bg-violet-50 text-[#9810FA]" },
}

function today(): string {
  const d = new Date()
  return [d.getFullYear(), d.getMonth() + 1, d.getDate()].map((n) => String(n).padStart(2, "0")).join("-")
}

function clock(value: string | null | undefined): string {
  return value ? new Date(value).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" }) : "—"
}

/** The people who came in today, latest arrival first. */
export function StaffToday() {
  const navigate = useNavigate()
  const date = today()
  const { data, isLoading, error } = useQuery({
    queryKey: ["attendance", "dashboard", date],
    queryFn: () => fetchAttendance({ date }),
    refetchInterval: 60_000,
  })
  const rows = (data ?? [])
    .filter((r) => r.check_in)
    .sort((a, b) => (b.check_in ?? "").localeCompare(a.check_in ?? ""))
    .slice(0, ROWS)

  return (
    <Card className="min-w-0 rounded-[10px] border-gray-200 py-0 shadow-sm">
      <CardContent className="p-4 sm:p-6">
        <div className="mb-4 flex items-center justify-between gap-3">
          <h2 className="text-lg font-bold text-[#101727] sm:text-xl">Staff Arrivals Today</h2>
          <Button asChild variant="outline" size="sm">
            <Link to={ROUTES.ATTENDANCE}>View all</Link>
          </Button>
        </div>
        {isLoading ? (
          <Loader2 className="mx-auto my-8 h-6 w-6 animate-spin text-[#155DFC]" />
        ) : error ? (
          <p className="py-8 text-center text-sm text-destructive">{(error as Error).message}</p>
        ) : !rows.length ? (
          <p className="py-8 text-center text-sm text-[#697282]">Nobody has checked in yet today.</p>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Employee</TableHead>
                <TableHead>Department</TableHead>
                <TableHead>Check-in</TableHead>
                <TableHead>Check-out</TableHead>
                <TableHead>Status</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((r) => {
                const name = r.staff_name || r.username || "Employee"
                const status = STATUS[r.status ?? ""]
                return (
                  <TableRow
                    key={r.id}
                    className={r.staff ? "cursor-pointer" : undefined}
                    onClick={r.staff ? () => navigate(getEmployeeDetailPath(r.staff as number)) : undefined}
                  >
                    <TableCell>
                      <div className="flex items-center gap-3">
                        <StaffAvatar profileImage={r.staff_photo || r.image} fullName={name} className="h-9 w-9" />
                        <span className="font-medium">{name}</span>
                      </div>
                    </TableCell>
                    <TableCell>{r.department || "—"}</TableCell>
                    <TableCell>{clock(r.check_in)}</TableCell>
                    <TableCell>{clock(r.check_out)}</TableCell>
                    <TableCell>
                      {status ? <Badge className={status.className}>{status.label}</Badge> : r.status || "—"}
                    </TableCell>
                  </TableRow>
                )
              })}
            </TableBody>
          </Table>
        )}
      </CardContent>
    </Card>
  )
}
