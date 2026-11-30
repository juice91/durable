export const SETTINGS_TABS = ["profile", "appearance", "chat", "shortcuts", "providers", "secrets", "connections", "connected-accounts", "apps", "api-keys", "members", "audit", "browser-data", "about"] as const;
export type SettingsTab = (typeof SETTINGS_TABS)[number];

export const settingsRoutes = {
  /** `/settings`: the Appearance tab. */
  settings: (): string => "/settings",
  /** `/settings?tab=<tab>`: one Settings tab (the selected tab lives in the URL). */
  settingsTab: (tab: SettingsTab): string => `/settings?tab=${tab}`,
  /** `/settings?tab=providers`: the model providers the server can reach (read-only). */
  settingsProviders: (): string => "/settings?tab=providers",
  /** `/settings?tab=api-keys`: the API keys tab (AGUI.13). */
  settingsApiKeys: (): string => "/settings?tab=api-keys",
  /** `/settings?tab=connected-accounts`: the person's own connections; where a provider sign-in lands. */
  settingsConnectedAccounts: (): string => "/settings?tab=connected-accounts",
  /** `/settings?tab=apps`: the organisation's apps and provider setup. */
  settingsApps: (): string => "/settings?tab=apps",
  /** `/settings?tab=members`: the tenant's members and roles (only when a membership plug-in is configured). */
  settingsMembers: (): string => "/settings?tab=members",
  /** `/settings?tab=audit`: the audit log (who changed what). */
  settingsAudit: (): string => "/settings?tab=audit",
};
