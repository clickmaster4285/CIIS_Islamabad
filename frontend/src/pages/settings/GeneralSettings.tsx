import { useEffect, useState } from "react"
import { Archive, Building2, Clock, Info } from "lucide-react"
import { InfoRow, LoadState, SettingsLayout, SettingsSection, StatusPill } from "@/components/settings/settings-ui"
import { useSystemInfo } from "@/lib/system-info-api"
import { locationLabel } from "@/lib/users-api"

export default function GeneralSettingsPage() {
  const { data, isLoading, error } = useSystemInfo()
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const t = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(t)
  }, [])

  // Server clock minus this PC's clock, from the last answer.
  const drift = data ? new Date(data.server.time).getTime() - data.receivedAt : 0
  const driftMin = Math.round(Math.abs(drift) / 60_000)

  return (
    <SettingsLayout title="General Settings" description="This server, its clock, and how long records are kept.">
      <LoadState loading={isLoading} error={error} />
      {data && (
        <div className="grid items-start gap-6 lg:grid-cols-2">
          <SettingsSection icon={Building2} title="This server" description="Which office this CIIS installation runs for">
            <InfoRow label="Organization">Pakistan Customs</InfoRow>
            <InfoRow label="Location">{locationLabel(data.server.location_code) || data.server.location_code}</InfoRow>
            <InfoRow label="Type" hint="City servers send their records to the head office">
              <StatusPill tone="blue">{data.server.is_head_office ? "Head office" : "City server"}</StatusPill>
            </InfoRow>
          </SettingsSection>

          <SettingsSection icon={Clock} title="Date & time" description="Used for attendance and logs">
            <InfoRow label="Server time" hint={data.server.timezone}>
              <span className="font-medium tabular-nums">
                {new Date(now + drift).toLocaleString("en-GB", {
                  timeZone: data.server.timezone,
                  dateStyle: "medium",
                  timeStyle: "medium",
                })}
              </span>
            </InfoRow>
            <InfoRow label="Compared with this PC" hint="A wrong server clock gives wrong attendance times">
              {driftMin < 1 ? (
                <StatusPill tone="green">Same time</StatusPill>
              ) : (
                <StatusPill tone="red">
                  {driftMin} min {drift > 0 ? "ahead" : "behind"}
                </StatusPill>
              )}
            </InfoRow>
          </SettingsSection>

          <SettingsSection
            icon={Archive}
            title="How long records are kept"
            description="Older ones may be removed by the clean-up jobs"
            className="lg:col-span-2"
          >
            <InfoRow label="Activity logs" hint="Sign-ins, page views and changes">
              {data.retention.activity_log_days} days
            </InfoRow>
            <InfoRow label="Movement clips">{data.retention.motion_clip_days} days</InfoRow>
            <InfoRow label="Danger clips" hint="Weapon, fire and similar alerts">
              {data.retention.danger_clip_days} days
            </InfoRow>
          </SettingsSection>

          <p className="flex items-start gap-2 text-xs text-muted-foreground lg:col-span-2">
            <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            These values are set on the server (backend/.env) by IT and take effect after a restart.
          </p>
        </div>
      )}
    </SettingsLayout>
  )
}
