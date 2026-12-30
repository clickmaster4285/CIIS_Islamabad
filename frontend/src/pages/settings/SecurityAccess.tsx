import { Ban, Clock, Info, Lock, ShieldCheck, Users } from "lucide-react"
import {
  InfoRow,
  LoadState,
  SettingsLayout,
  SettingsSection,
  StatTile,
  StatusPill,
} from "@/components/settings/settings-ui"
import { useSystemInfo } from "@/lib/system-info-api"

export default function SecurityAccessPage() {
  const { data, isLoading, error } = useSystemInfo()
  const s = data?.security
  const o = s?.overview
  return (
    <SettingsLayout
      title="Security & Access"
      description="The sign-in rules that are active now."
    >
      <LoadState loading={isLoading} error={error} />
      {s && (
        <div className="space-y-6">
          {o && (
            <div className="grid gap-4 sm:grid-cols-2">
              <StatTile icon={Users} label="Active users" value={o.users} />
              <StatTile icon={ShieldCheck} label="Admin accounts" value={o.admins} />
            </div>
          )}

          <div className="grid items-start gap-6 lg:grid-cols-2">
            <SettingsSection icon={Lock} title="Passwords" description="Checked whenever a password is set">
              <InfoRow label="Minimum length">{s.password_min_length} characters</InfoRow>
              <InfoRow label="Only numbers">Not allowed</InfoRow>
              <InfoRow label="Common passwords" hint="Such as password123">
                Not allowed
              </InfoRow>
              <InfoRow label="Similar to the username">Not allowed</InfoRow>
            </SettingsSection>

            <SettingsSection icon={Ban} title="Wrong sign-in tries" description={`Counted over ${s.window_minutes} minutes`}>
              <InfoRow label="On one account, from one address" hint={`Then locked there for ${s.window_minutes} minutes`}>
                {s.ip_max_failures > 0 ? `${s.ip_max_failures} tries` : <StatusPill tone="red">No limit</StatusPill>}
              </InfoRow>
              <InfoRow label="On one account, all addresses" hint={`Then locked for ${s.window_minutes} minutes`}>
                {s.account_max_failures > 0 ? (
                  `${s.account_max_failures} tries`
                ) : (
                  <StatusPill tone="red">No limit</StatusPill>
                )}
              </InfoRow>
            </SettingsSection>

            <SettingsSection icon={Clock} title="Sessions & records">
              <InfoRow label="Signed out automatically after">
                {s.session_hours > 0 ? `${s.session_hours} hours` : <StatusPill tone="red">Never</StatusPill>}
              </InfoRow>
              <InfoRow label="Activity logs" hint="Sign-ins, page views and changes">
                Kept {s.activity_log_days} days
              </InfoRow>
            </SettingsSection>
          </div>

          <p className="flex items-start gap-2 text-xs text-muted-foreground">
            <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            These rules are set on the server (backend/.env) by IT and take effect after a restart, so nobody can weaken
            them from a browser.
          </p>
        </div>
      )}
    </SettingsLayout>
  )
}
