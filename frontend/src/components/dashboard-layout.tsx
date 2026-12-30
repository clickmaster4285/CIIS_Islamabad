import { useState, useCallback, useEffect } from "react"
import { Outlet } from "react-router-dom"
import { Sidebar } from "@/components/dashboard/sidebar"
import { Header } from "@/components/dashboard/header"
import { ActivityLogger } from "@/components/activity-logger"
import { OfficerGpsReporter } from "@/components/gps/officer-gps-reporter"
import { SessionPermissionSync } from "@/components/session-permission-sync"
import { AccessPassNotifier } from "@/components/access-pass-notifier"
import { RealtimeBridge } from "@/components/realtime-bridge"
import { VoiceAgentWidget } from "@/components/voice-agent/voice-agent-widget"
import { Spinner } from "@/components/ui/spinner"
import { Button } from "@/components/ui/button"
import { getStoredUser } from "@/lib/auth"
import { refreshLists, useListsStatus } from "@/lib/lists"
import { getNavSectionsForRole, type NavGroup, type NavItem } from "@/routes/config"
import { prefetchHrefsIdle, prefetchPriorityPages } from "@/routes/prefetch"

function collectNavHrefs(limit = 80): string[] {
  const user = getStoredUser()
  const sections = getNavSectionsForRole(user?.role, user?.allowed_modules)
  const hrefs: string[] = ["/"]
  const walk = (nodes: (NavItem | NavGroup)[]) => {
    for (const node of nodes) {
      if ("href" in node) {
        hrefs.push(node.href)
        continue
      }
      if (node.overviewHref) hrefs.push(node.overviewHref)
      walk(node.children)
    }
  }
  for (const section of sections) walk(section.items)
  return [...new Set(hrefs)].slice(0, limit)
}

/** Pages open once the central lists (roles, locations, …) are here, so no form starts with empty dropdowns. */
function PageOutlet() {
  const status = useListsStatus()

  useEffect(() => {
    let last = Date.now()
    void refreshLists()
    // Coming back to the tab picks up entries that were added meanwhile.
    const onVisible = () => {
      if (document.visibilityState !== "visible" || Date.now() - last < 60_000) return
      last = Date.now()
      void refreshLists()
    }
    document.addEventListener("visibilitychange", onVisible)
    return () => document.removeEventListener("visibilitychange", onVisible)
  }, [])

  if (status === "loading")
    return (
      <div className="flex justify-center py-10">
        <Spinner className="h-6 w-6 text-[#3b82f6]" />
      </div>
    )
  return (
    <>
      {status === "failed" && (
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-300 bg-amber-50 px-4 py-2 text-sm text-amber-900">
          The lists of roles, locations and offices could not be loaded, so some dropdowns are empty.
          <Button variant="outline" size="sm" onClick={() => void refreshLists()}>
            Try again
          </Button>
        </div>
      )}
      <Outlet />
    </>
  )
}

export function DashboardLayout() {
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false)
  const openMobileSidebar = useCallback(() => setMobileSidebarOpen(true), [])
  const setMobileOpen = useCallback((open: boolean) => setMobileSidebarOpen(open), [])

  useEffect(() => {
    prefetchPriorityPages()
    const id = window.setTimeout(() => prefetchHrefsIdle(collectNavHrefs()), 50)
    return () => window.clearTimeout(id)
  }, [])

  return (
    <div className="flex min-h-screen min-w-0 max-w-full overflow-x-hidden bg-[#f8fafc]">
      <ActivityLogger />
      <OfficerGpsReporter />
      <SessionPermissionSync />
      {/* Socket.IO → React Query invalidation (replaces page polling) */}
      <RealtimeBridge />
      <AccessPassNotifier />
      {/* "Hello Customs" voice agent — renders nothing for roles not enabled on the backend */}
      <VoiceAgentWidget />
      <Sidebar mobileOpen={mobileSidebarOpen} onMobileOpenChange={setMobileOpen} />
      <div className="flex min-w-0 w-full max-w-full flex-1 flex-col md:ml-[240px] lg:ml-[280px] xl:ml-[333px]">
        <Header onMenuClick={openMobileSidebar} />
        <main className="flex-1 min-w-0 w-full max-w-full px-3 pt-24 pb-4 sm:px-4 md:pt-20 lg:px-6 xl:px-8">
          <PageOutlet />
        </main>
      </div>
    </div>
  )
}
