import { apiHeaders, ApiError, apiErrorFromResponse, BASE_URL } from "./api";
import { revisionKey, trackAll, writeResource } from "./revisions";

/**
 * Connected accounts (docs/design/connected-accounts.md): a tenant's apps and OAuth clients, and the signed-in
 * person's own connections. Nothing here stores a ticket, a token or an account address.
 */

export interface Capability {
  id: string;
  title: string;
  kind: "read" | "private_write" | "outward";
}

export interface App {
  slug: string;
  title: string;
  summary: string;
  kind: string;
  provider: string;
  directory_id: string | null;
  bot_access: "admin" | "any_owner";
  enabled: boolean;
  revision: number;
  capabilities: Capability[];
  /** An OAuth client is registered, usable, and its secret exists. */
  configured: boolean;
}

export interface DirectoryEntry {
  id: string;
  title: string;
  summary: string;
  provider: string;
  capabilities: Capability[];
}

export interface OAuthClientInfo {
  client_id: string;
  client_secret_ref: string;
  capabilities: string[];
  broken_code: string | null;
  revision: number;
}

export interface ProviderSetup {
  provider: string;
  title: string;
  /** What to register at the provider; null while the server has no public address. */
  redirect_uri: string | null;
  capabilities: Capability[];
  client: OAuthClientInfo | null;
}

export type AccountStatus = "active" | "needs_reauth" | "revoking" | "revoked";

export interface Account {
  id: string;
  /** The account at the provider; answered to its owner only. */
  address: string | null;
  status: AccountStatus;
  is_default: boolean;
  capabilities: string[];
  connected_at: string;
  last_used_at: string | null;
}

export interface Connection {
  app: string;
  title: string;
  accounts: Account[];
}

export interface Disconnected {
  disconnected: boolean;
  revocation_pending: boolean;
  also_ended: string[];
}

export const ACCOUNT_CODE_TEXT: Record<string, string> = {
  not_a_person: "Connected accounts belong to a person. Sign in yourself to manage them.",
  oauth_client_missing: "An admin has not set up this provider yet.",
  oauth_client_broken: "The provider refused the platform's OAuth client. An admin must save it again.",
  oauth_client_secret_missing: "The OAuth client's secret is missing. An admin must set it.",
  external_base_url_unset: "The server has no public address, so a provider cannot send you back.",
  return_target_unknown: "The server does not know this page as a return target (EAP_ACCOUNT_RETURN_URLS).",
  app_disabled: "This app is turned off.",
  capability_unavailable: "The provider setup allows none of what this app needs.",
  flow_not_open: "This sign-in has ended. Connect again.",
  flow_ticket_invalid: "This sign-in could not be confirmed. Connect again.",
  flow_not_found: "This sign-in was started by somebody else, or has ended. Connect again.",
  account_disconnecting: "This account is still being disconnected. Try again in a few minutes.",
  no_refresh_token: "The provider gave no lasting access, so nothing was connected. Connect again.",
  account_mismatch: "You signed in to another account than the connected one. Use “Add another account” to add it.",
  provider_unavailable: "The provider did not answer. Try again.",
  provider_refused: "The provider refused the sign-in. Connect again.",
  account_needs_reauth: "The provider no longer accepts this connection. Reconnect it.",
};

export class AccountsError extends ApiError {
  constructor(status: number, message: string, public code: string | undefined, public alsoEnds: string[] = []) {
    super(status, message);
    this.name = "AccountsError";
  }
}

/** `path` is relative to the API root (`/api/v1`); the prefix is added here and only here. */
async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = apiHeaders({ "Content-Type": "application/json", ...(init.headers as Record<string, string> | undefined) });
  const response = await fetch(`${BASE_URL}/api/v1${path}`, { ...init, headers, cache: "no-store" });
  if (response.ok) return (response.status === 204 ? undefined : await response.json()) as T;
  const body = await response.clone().json().catch(() => null) as { code?: unknown; errors?: unknown } | null;
  const error = await apiErrorFromResponse(response);
  if (error.name === "ConflictError") throw error;
  const code = typeof body?.code === "string" ? body.code : undefined;
  const alsoEnds = Array.isArray(body?.errors) ? body.errors.filter((e): e is string => typeof e === "string") : [];
  throw new AccountsError(response.status, (code && ACCOUNT_CODE_TEXT[code]) || error.message, code, alsoEnds);
}

const enc = encodeURIComponent;
const post = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: "POST", ...(body === undefined ? {} : { body: JSON.stringify(body) }) });

// Apps and provider setup.

export async function listApps(): Promise<App[]> {
  return trackAll((await request<{ items: App[] }>("/apps")).items, (a) => revisionKey.app(a.slug));
}
export const listDirectory = async () => (await request<{ items: DirectoryEntry[] }>("/app-directory")).items;
export const addApp = (directoryId: string) => post<App>("/apps", { directory_id: directoryId });
export const updateApp = (slug: string, body: Partial<Pick<App, "enabled" | "bot_access" | "title">>) =>
  writeResource(revisionKey.app(slug), (headers) =>
    request<App>(`/apps/${enc(slug)}`, { method: "PATCH", headers, body: JSON.stringify(body) }));
export const removeApp = (slug: string) => request<void>(`/apps/${enc(slug)}`, { method: "DELETE" });

export async function listProviderSetup(): Promise<ProviderSetup[]> {
  const items = (await request<{ items: ProviderSetup[] }>("/oauth-clients")).items;
  trackAll(items.flatMap((p) => (p.client ? [{ ...p.client, provider: p.provider }] : [])), (c) => revisionKey.oauthClient(c.provider));
  return items;
}

export interface OAuthClientForm {
  client_id: string;
  secretName: string;
  capabilities: string[];
  confirmNewClient?: boolean;
}

export const putOAuthClient = (provider: string, form: OAuthClientForm) =>
  writeResource(revisionKey.oauthClient(provider), (headers) =>
    request<OAuthClientInfo>(`/oauth-clients/${enc(provider)}`, {
      method: "PUT",
      headers,
      body: JSON.stringify({
        client_id: form.client_id.trim(),
        client_secret_ref: `secret:${form.secretName}`,
        capabilities: form.capabilities,
        confirm_new_client: form.confirmNewClient ?? false,
      }),
    }));

// The signed-in person's own connections.

export const listMyConnections = async () => (await request<{ items: Connection[] }>("/me/connections")).items;
export const connectApp = (slug: string, anotherAccount = false) =>
  post<{ flow_id: string; authorization_url: string }>(`/me/apps/${enc(slug)}/connect`, { return_to: "studio", another_account: anotherAccount });
export const completeConnect = (flow: string, ticket: string) =>
  post<{ app: string; account: Account }>(`/me/connect-flows/${enc(flow)}`, { ticket });
export const disconnectPreview = (slug: string) =>
  request<{ accounts: number; also_ends: string[] }>(`/me/apps/${enc(slug)}/disconnect-preview`);
export const disconnectApp = (slug: string, alsoEnds: string[]) =>
  post<Disconnected>(`/me/apps/${enc(slug)}/disconnect`, { also_ends: alsoEnds });
export const makeDefaultAccount = (slug: string, account: string) =>
  post<void>(`/me/apps/${enc(slug)}/accounts/${enc(account)}/default`);
export const checkAccount = (account: string) =>
  post<{ status: AccountStatus; error_code: string | null }>(`/me/accounts/${enc(account)}/check`);
export const disconnectAccount = (account: string) => post<Disconnected>(`/me/accounts/${enc(account)}/disconnect`);

/** Leave Studio for the provider's sign-in page (a seam for tests). */
export const openProvider = (url: string) => window.location.assign(url);

export type Landing = { kind: "complete"; flow: string; ticket: string } | { kind: "failed" };

/**
 * What a sign-in came back with, read once: the ticket (in the fragment) and the failure marker are removed from the
 * address and the history entry before anything else happens.
 */
export function takeLanding(view: Window): Landing | null {
  const url = new URL(view.location.href);
  const fragment = new URLSearchParams(url.hash.replace(/^#/, ""));
  const flow = fragment.get("flow");
  const ticket = fragment.get("ticket");
  const failed = url.searchParams.get("status") === "failed";
  if (!(flow && ticket) && !failed) return null;
  url.searchParams.delete("status");
  url.hash = "";
  view.history.replaceState(view.history.state, "", url.pathname + url.search);
  return flow && ticket ? { kind: "complete", flow, ticket } : { kind: "failed" };
}
