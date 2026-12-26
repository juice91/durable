"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Monitor, Moon, Sun } from "lucide-react";
import { BASE_URL } from "@/lib/api";
import { cn } from "@/lib/cn";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import { routes } from "@/lib/routes";
import { SETTINGS_TABS, type SettingsTab } from "@/lib/routes/settings";
import { applySidebarAttribute, SIDEBAR_STORAGE_KEY } from "@/lib/sidebarPref";
import type { ThemePreference } from "@/lib/theme";
import { studioVersion } from "@/components/frame/Sidebar";
import { ShortcutTable } from "@/components/shortcuts/ShortcutTable";
import { ApiKeysSection } from "@/components/apiKeys/ApiKeysSection";
import { AuditSection } from "@/components/audit/AuditSection";
import { MembersSection } from "./MembersSection";
import { OAuthClientsSection, useOAuthClientsAllowed } from "./OAuthClientsSection";
import { ProfileSection } from "./ProfileSection";
import { canReadAudit, hasMembers } from "@/lib/iam";
import { useCapabilities } from "@/lib/useIam";
import { SecretsSection } from "./SecretsSection";
import { ConnectionsSection } from "./ConnectionsSection";
import { ProvidersSettings } from "./ProvidersSettings";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { useTheme } from "@/components/theme/ThemeProvider";
import { useChatProtocol, type ChatProtocol } from "@/components/chat/chatProtocol";
import { Button, focusRing } from "@/components/ui/Button";
import { SegmentedControl } from "@/components/ui/SegmentedControl";
import { toast } from "@/components/ui/Toaster";
import { BROWSER_DATA, browserDataCounts, clearBrowserData, type ClearGroup } from "./browserData";

const iconProps = { strokeWidth: ICON_STROKE_WIDTH, "aria-hidden": true } as const;

const THEME_OPTIONS: { value: ThemePreference; label: string; icon: React.ReactNode }[] = [
  { value: "system", label: "System", icon: <Monitor {...iconProps} /> },
  { value: "light", label: "Light", icon: <Sun {...iconProps} /> },
  { value: "dark", label: "Dark", icon: <Moon {...iconProps} /> },
];

const CLEAR_COPY: Record<ClearGroup, { testId: string; button: string; title: string; description: string; done: string; none: string }> = {
  layout: {
    testId: "settings-clear-layout",
    button: "Clear layout preferences",
    title: "Clear layout preferences?",
    description: "The sidebar, panel and pane sizes and the last agent go back to their defaults. Your theme is kept.",
    done: "Layout preferences cleared",
    none: "There were no layout preferences to clear.",
  },
  presets: {
    testId: "settings-clear-presets",
    button: "Clear request-context presets",
    title: "Clear request-context presets?",
    description: "Every saved request-context value, for every agent, is removed from this browser. This cannot be undone.",
    done: "Request-context presets cleared",
    none: "There were no request-context presets to clear.",
  },
};

function Section({ id, testId, title, description, children }: { id: string; testId: string; title: string; description?: React.ReactNode; children: React.ReactNode }) {
  return (
    <section aria-labelledby={`settings-${id}`} data-testid={testId} className="flex min-w-0 flex-col gap-3 rounded-lg border border-border p-4">
      <div className="flex min-w-0 flex-col gap-1">
        <h2 id={`settings-${id}`} className="text-title font-semibold text-foreground">
          {title}
        </h2>
        {description ? <p className="text-label text-muted-foreground">{description}</p> : null}
      </div>
      {children}
    </section>
  );
}

function AppearanceSection() {
  const { theme, setTheme } = useTheme();
  return (
    <Section id="appearance" testId="settings-appearance" title="Appearance" description="System follows your operating system's light or dark setting.">
      <div data-testid="settings-theme">
        <SegmentedControl<ThemePreference> label="Theme" options={THEME_OPTIONS} value={theme} onValueChange={setTheme} />
      </div>
    </Section>
  );
}

const CHAT_PROTOCOL_OPTIONS: { value: ChatProtocol; label: string }[] = [
  { value: "agui", label: "AG-UI" },
  { value: "native", label: "Native" },
];

/** The agent Chat tab's protocol (AGUI.12, Q6): AG-UI by default, the native stream as a fallback. */
function ChatSection() {
  const [protocol, setProtocol] = useChatProtocol();
  return (
    <Section
      id="chat"
      testId="settings-chat"
      title="Chat"
      description="How the agent Chat tab streams its answers. AG-UI is the default; Native uses Studio's own run stream. Every other screen is unaffected."
    >
      <div data-testid="settings-chat-protocol">
        <SegmentedControl<ChatProtocol> label="Chat protocol" options={CHAT_PROTOCOL_OPTIONS} value={protocol} onValueChange={setProtocol} />
      </div>
    </Section>
  );
}

function plural(count: number, one: string, many: string) {
  return `${count} ${count === 1 ? one : many}`;
}

function BrowserDataSection() {
  // Read after mount: the server has no storage, and the first client render must match it.
  const [counts, setCounts] = useState<Record<string, number> | null>(null);
  const [confirming, setConfirming] = useState<ClearGroup | null>(null);
  const [status, setStatus] = useState<string | null>(null);

  const refresh = useCallback(() => setCounts(browserDataCounts()), []);
  useEffect(refresh, [refresh]);

  const clear = useCallback(
    (group: ClearGroup) => {
      setConfirming(null);
      const result = clearBrowserData(group);
      const copy = CLEAR_COPY[group];
      if (result === null || (result.removed.length === 0 && result.failed.length > 0)) {
        setStatus("Browser storage is not available, so nothing was cleared.");
        toast.error("Browser storage is not available");
      } else if (result.failed.length > 0) {
        const total = result.removed.length + result.failed.length;
        setStatus(`Cleared ${result.removed.length} of ${plural(total, "item", "items")}; the browser refused to remove the rest.`);
        toast.error(`${copy.done} only in part`);
      } else if (result.removed.length === 0) {
        setStatus(copy.none);
        toast(copy.none);
      } else {
        const message = `${copy.done} (${plural(result.removed.length, "item", "items")}).`;
        setStatus(message);
        toast.success(copy.done);
      }
      // The sidebar follows its attribute; resetting it shows the default now without writing storage.
      if (group === "layout" && result?.removed.includes(SIDEBAR_STORAGE_KEY)) applySidebarAttribute(false);
      refresh();
    },
    [refresh],
  );

  return (
    <Section
      id="browser-data"
      testId="settings-browser-data"
      title="Data in this browser"
      description="Studio keeps these in this browser's local storage, unencrypted, on this device only."
    >
      <div className="min-w-0 overflow-x-auto">
        <table className="w-full text-label" data-testid="browser-data-table">
          <thead>
            <tr className="border-b border-border text-left text-caption text-muted-foreground">
              <th scope="col" className="py-1.5 pr-3 font-medium">Item</th>
              <th scope="col" className="py-1.5 text-right font-medium">Stored</th>
            </tr>
          </thead>
          <tbody>
            {BROWSER_DATA.map((entry) => {
              const count = counts?.[entry.id];
              const prefixed = entry.prefixes.length > 0;
              return (
                <tr key={entry.id} data-browser-data={entry.id} className="border-b border-border last:border-b-0">
                  <td className="min-w-0 py-1.5 pr-3">
                    <div className="text-foreground">{entry.label}</div>
                    <div className="text-caption text-muted-foreground">{entry.description}</div>
                  </td>
                  <td className="whitespace-nowrap py-1.5 text-right tabular-nums text-muted-foreground">
                    {count === undefined ? "…" : count === 0 ? "Not set" : prefixed ? `${count} saved` : "Saved"}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div className="flex flex-wrap gap-2">
        {(Object.keys(CLEAR_COPY) as ClearGroup[]).map((group) => (
          <Button key={group} variant="secondary" size="sm" onClick={() => setConfirming(group)} data-testid={CLEAR_COPY[group].testId}>
            {CLEAR_COPY[group].button}
          </Button>
        ))}
      </div>
      <p role="status" data-testid="settings-clear-status" className="min-h-5 text-label text-muted-foreground">
        {status}
      </p>
      {confirming ? (
        <ConfirmDialog
          title={CLEAR_COPY[confirming].title}
          description={CLEAR_COPY[confirming].description}
          confirmLabel="Clear"
          destructive
          onConfirm={() => clear(confirming)}
          onCancel={() => setConfirming(null)}
        />
      ) : null}
    </Section>
  );
}

function ProvidersSection() {
  return (
    <Section id="providers" testId="settings-providers" title="Model providers" description="The providers the server reaches for models, their status and the models they list. Read-only: keys come from the server's environment.">
      <ProvidersSettings embedded />
    </Section>
  );
}

function AboutSection() {
  const version = studioVersion();
  return (
    <Section id="about" testId="settings-about" title="About">
      <dl className="grid min-w-0 grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 text-label">
        <dt className="text-muted-foreground">Studio version</dt>
        <dd data-testid="settings-version" className="min-w-0 break-words font-mono text-foreground">{version ?? "Not set"}</dd>
        <dt className="text-muted-foreground">API base URL</dt>
        <dd data-testid="settings-api-base" className="min-w-0 break-all font-mono text-foreground">{BASE_URL}</dd>
      </dl>
      <p className="text-caption text-muted-foreground">Both come from the build environment and cannot be changed here.</p>
    </Section>
  );
}

// The "connected-accounts" and "apps" tabs are hidden until connected accounts are in use. To bring them back, add both ids
// to SETTINGS_TABS (lib/routes/settings.ts), and here to TAB_LABELS, SETTINGS_GROUPS and TAB_CONTENT, with
// <ConnectedAccountsSection /> (Personal) and <AppsSection /> (Workspace) imported from this folder.
const TAB_LABELS: Record<SettingsTab, string> = {
  profile: "Profile",
  appearance: "Appearance",
  chat: "Chat",
  shortcuts: "Shortcuts",
  providers: "Providers",
  secrets: "Secrets",
  connections: "Connections",
  "api-keys": "API keys",
  "oauth-clients": "OAuth clients",
  members: "Members",
  audit: "Audit",
  "browser-data": "Browser data",
  about: "About",
};

/** The section list, in reading order: whose setting it is. Every SETTINGS_TABS id is in exactly one group. */
const SETTINGS_GROUPS: { id: string; title: string; tabs: SettingsTab[] }[] = [
  { id: "personal", title: "Personal", tabs: ["profile", "appearance", "chat", "shortcuts"] },
  { id: "workspace", title: "Workspace", tabs: ["providers", "secrets", "connections", "api-keys", "members", "audit"] },
  { id: "platform", title: "Platform", tabs: ["oauth-clients"] },
  { id: "browser", title: "This browser", tabs: ["browser-data", "about"] },
];

/**
 * The sections as grouped links, styled like the sidebar: a column beside the content, and below `md` wrapped rows above
 * it, so no entry is ever out of sight. Navigation, not an ARIA tablist: each section is its own URL.
 */
function SettingsNav({ visible, current }: { visible: SettingsTab[]; current: SettingsTab }) {
  return (
    <nav aria-label="Settings sections" className="flex min-w-0 flex-col gap-2 md:w-48 md:shrink-0">
      {SETTINGS_GROUPS.map((group) => {
        const tabs = group.tabs.filter((id) => visible.includes(id));
        if (tabs.length === 0) return null;
        const titleId = `settings-group-${group.id}`;
        return (
          <div key={group.id} className="flex min-w-0 flex-col gap-0.5">
            <span id={titleId} className="px-2 pb-1 pt-3 text-caption font-semibold uppercase tracking-wide text-muted-foreground">
              {group.title}
            </span>
            <ul aria-labelledby={titleId} className="flex flex-wrap gap-0.5 md:flex-col md:flex-nowrap">
              {tabs.map((id) => (
                <li key={id} className="min-w-0">
                  <Link
                    href={routes.settingsTab(id)}
                    scroll={false}
                    aria-current={id === current ? "page" : undefined}
                    data-testid={`settings-tab-${id}`}
                    className={cn(
                      "flex h-sidebar-item min-w-0 items-center rounded-md px-2 text-label font-medium text-foreground transition-colors motion-reduce:transition-none",
                      "hover:bg-fill-hover",
                      id === current && "bg-fill-selected",
                      focusRing,
                    )}
                  >
                    <span className="truncate">{TAB_LABELS[id]}</span>
                  </Link>
                </li>
              ))}
            </ul>
          </div>
        );
      })}
    </nav>
  );
}

function ShortcutsSection() {
  return (
    <Section id="shortcuts" testId="settings-shortcuts" title="Keyboard shortcuts" description="Single keys work when focus is not in a text field. Press ? anywhere to see this list.">
      <ShortcutTable headingLevel={3} />
    </Section>
  );
}

const TAB_CONTENT: Record<SettingsTab, () => React.ReactNode> = {
  profile: () => <ProfileSection />,
  appearance: () => <AppearanceSection />,
  chat: () => <ChatSection />,
  shortcuts: () => <ShortcutsSection />,
  providers: () => <ProvidersSection />,
  secrets: () => <SecretsSection />,
  connections: () => <ConnectionsSection />,
  "api-keys": () => <ApiKeysSection />,
  "oauth-clients": () => <OAuthClientsSection />,
  members: () => <MembersSection />,
  audit: () => <AuditSection />,
  "browser-data": () => <BrowserDataSection />,
  about: () => <AboutSection />,
};

function parseTab(value: string | null): SettingsTab {
  return (SETTINGS_TABS as readonly string[]).includes(value ?? "") ? (value as SettingsTab) : "appearance";
}

/** The Settings page body: the section list and the selected section, which lives in the URL (`/settings?tab=secrets`). */
export function SettingsSections() {
  const requested = parseTab(useSearchParams().get("tab"));
  // A section that would only say "not allowed" is not shown: Members needs a membership source and the right to manage it
  // (design 7.2), Audit the right to read it, OAuth clients the platform client admin role. While the capabilities load neither is there; the server refuses anyway.
  const caps = useCapabilities();
  // OAuth clients are the platform's, not the tenant's: the tab is there only when the API lets this person manage them
  // (a listed platform client admin; 403 or 404 means no).
  const clientsAllowed = useOAuthClientsAllowed();
  const visible = SETTINGS_TABS.filter(
    (id) =>
      (id !== "members" || hasMembers(caps ?? null)) &&
      (id !== "audit" || (caps !== undefined && canReadAudit(caps))) &&
      (id !== "oauth-clients" || clientsAllowed === true),
  );
  const tab: SettingsTab = visible.includes(requested) ? requested : "appearance";
  return (
    <div className="mx-auto flex w-full min-w-0 max-w-3xl flex-col gap-4 px-4 py-6 md:max-w-none md:flex-row md:items-start md:justify-center md:gap-6">
      <SettingsNav visible={visible} current={tab} />
      <div data-testid="settings-content" className="min-w-0 md:max-w-[46rem] md:flex-1">
        {TAB_CONTENT[tab]()}
      </div>
    </div>
  );
}
