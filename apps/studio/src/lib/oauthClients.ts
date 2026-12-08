// The platform's registered OAuth clients (/api/v1/platform/oauth-clients, docs/mcp-control.md "Connect an OAuth client").
// Only a platform client admin who is also a tenant admin is let in: any other caller gets 403, and while MCP OAuth is
// off the routes answer 404, so Studio hides the screen on either (`clientsHidden`).
//
// A confidential client's secret is in the create answer only, once. Studio keeps it in the create dialog's state while
// that dialog is open and nowhere else: never in storage, the URL, a toast or a log; the list has no secret to show.
import { ApiError, apiErrorFromResponse, apiHeaders, BASE_URL } from "./api";

export type ClientAuthMethod = "none" | "client_secret_post" | "client_secret_basic";
export type ClientScope = "architect" | "mcp" | "manage";

export interface OAuthClient {
  id: string;
  name: string;
  redirect_uris: string[];
  token_endpoint_auth_method: ClientAuthMethod;
  allowed_scopes: string[];
  loopback_allowed: boolean;
  enabled: boolean;
  created_at: string;
  /** Live connections of the client over every tenant: what disabling or deleting it stops. */
  active_connections: number;
}

/** POST answer: the client plus its secret (a confidential client's), returned this once. */
export interface OAuthClientCreated extends OAuthClient {
  client_secret: string | null;
}

export interface OAuthClientCreate {
  name: string;
  redirect_uris: string[];
  auth_method: ClientAuthMethod;
  allowed_scopes: ClientScope[];
  loopback_allowed: boolean;
}

/** The fields of a client that can be changed; one left out stays. `redirect_uris` is the whole new list. */
export interface OAuthClientPatch {
  name?: string;
  redirect_uris?: string[];
  allowed_scopes?: ClientScope[];
  enabled?: boolean;
}

/** The API's limit (a 422 past it). */
export const MAX_REDIRECT_URIS = 10;

export const AUTH_METHOD_LABELS: Record<ClientAuthMethod, string> = {
  none: "Public client (PKCE, no secret)",
  client_secret_post: "Confidential: secret in the request body",
  client_secret_basic: "Confidential: secret in the Authorization header",
};

const BASE = `${BASE_URL}/api/v1/platform/oauth-clients`;

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${BASE}${path}`, {
    ...init,
    // The create answer holds the secret: never let a cache keep it.
    cache: "no-store",
    headers: { "Content-Type": "application/json", ...apiHeaders() },
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  if (response.status === 204) return undefined as T;
  return response.json();
}

export const listOAuthClients = async (): Promise<OAuthClient[]> => (await call<{ items: OAuthClient[] }>("")).items ?? [];

export const createOAuthClient = (body: OAuthClientCreate): Promise<OAuthClientCreated> =>
  call("", { method: "POST", body: JSON.stringify(body) });

export const updateOAuthClient = (id: string, patch: OAuthClientPatch): Promise<OAuthClient> =>
  call(`/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(patch) });

export const setOAuthClientEnabled = (id: string, enabled: boolean): Promise<OAuthClient> => updateOAuthClient(id, { enabled });

/** Ends every connection of the client and removes it; it cannot be undone. */
export const deleteOAuthClient = (id: string): Promise<void> => call(`/${encodeURIComponent(id)}`, { method: "DELETE" });

/** The client as listed: the create answer without its secret. */
export function withoutClientSecret(created: OAuthClientCreated): OAuthClient {
  const rest: OAuthClient & { client_secret?: string | null } = { ...created };
  delete rest.client_secret;
  return rest;
}

/** True when the API does not let this person in (403) or MCP OAuth is off (404): the screen is not shown at all. */
export const clientsHidden = (reason: unknown): boolean => reason instanceof ApiError && (reason.status === 403 || reason.status === 404);

/** One redirect URI per line (commas also split), trimmed, without blanks or repeats. */
export function parseRedirectUris(text: string): string[] {
  return Array.from(new Set(text.split(/[\n,]/).map((item) => item.trim()).filter(Boolean)));
}
