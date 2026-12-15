// The person's side of connecting a chat product over MCP OAuth (/api/v1/agent-access/oauth, docs/mcp-control.md):
// look up the short code the chat product shows, approve with the scopes ticked, or deny; list and revoke one's own
// connections. Whether the browser is the one that started the request is the server's finding (it reads the
// cookie the authorize page set), never a field Studio sends. For that browser only, a decision answers with the
// redirect back to the chat product, built by the server; Studio follows it and never makes one of its own.
import { apiErrorFromResponse, apiHeaders, BASE_URL } from "./api";

export interface ConsentView {
  request_id: string;
  client_name: string;
  /** Where the chat product will be sent back to (host only). */
  redirect_host: string;
  scopes: string[];
  resource: string;
  /** True when this browser is the one that opened the authorize page. */
  same_browser: boolean;
  expires_at: string;
}

export interface OAuthGrant {
  id: string;
  client_id: string;
  client_name: string | null;
  /** The API key that backs the connection; the admin's API keys page lists the connection under it. */
  backing_key_id: string;
  subject: string;
  display_name: string;
  scopes: string[];
  created_at: string;
  expires_at: string;
  revoked_at: string | null;
  last_used_at: string | null;
}

/** What each scope lets the chat product do, in the words the consent card shows. */
export const SCOPE_TEXT: Record<string, string> = {
  architect: "Talk to the Architect, read this workspace (agents, workflows, runs with their input and output, knowledge, shared memory and approvals), approve the publish cards of workflows designed in this chat, and start published workflows or change schedules after you approve each one",
  mcp: "Read what you can read in this workspace through the MCP endpoint",
  manage: "Create and change drafts, and start runs, through the MCP endpoint",
};

/** The scope's sentence, or the bare scope name for one this Studio does not know. */
export function scopeText(scope: string): string {
  return SCOPE_TEXT[scope] ?? scope;
}

const BASE = `${BASE_URL}/api/v1/agent-access/oauth`;

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${BASE}${path}`, {
    ...init,
    cache: "no-store",
    // The authorize page's cookie must come along: it is how the server tells the same browser.
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...apiHeaders() },
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  if (response.status === 204) return undefined as T;
  return response.json();
}

/** Shows what the chat product asked for. 404: no such pending request (a wrong or old code); 429: too many tries. */
export const lookupConsent = (code: string): Promise<ConsentView> =>
  call("/requests/lookup", { method: "POST", body: JSON.stringify({ code: code.trim() }) });

export interface Approval {
  grant_id: string;
  /** Back to the chat product, with its code. Null in any browser but the one that opened the authorize page. */
  redirect_to: string | null;
}

/** Approves the request with exactly the scopes ticked. */
export const approveConsent = (requestId: string, scopes: string[]): Promise<Approval> =>
  call(`/requests/${encodeURIComponent(requestId)}/approve`, { method: "POST", body: JSON.stringify({ scopes }) });

/** Denies the request. Resolves to the redirect back to the chat product in the same browser, else null. */
export const denyConsent = async (requestId: string): Promise<string | null> =>
  (await call<{ redirect_to: string } | undefined>(`/requests/${encodeURIComponent(requestId)}/deny`, { method: "POST" }))?.redirect_to ?? null;

export const listMyGrants = async (): Promise<OAuthGrant[]> => (await call<{ items: OAuthGrant[] }>("/grants")).items ?? [];

/** Every connection of the tenant, revoked and expired ones included: a tenant admin's view (403 for anyone else). */
export const listAllGrants = async (): Promise<OAuthGrant[]> => (await call<{ items: OAuthGrant[] }>("/grants?all=true")).items ?? [];

/** Ends a connection: its owner's, or (an admin) anyone's. The next call with its token answers 401. 404: already gone. */
export const revokeMyGrant = (id: string): Promise<void> => call(`/grants/${encodeURIComponent(id)}`, { method: "DELETE" });

export type GrantStatus = "active" | "revoked" | "expired";

/** What a connection is now: ended by a person, past its end date, or live. */
export function grantStatus(grant: Pick<OAuthGrant, "revoked_at" | "expires_at">, now: number = Date.now()): GrantStatus {
  if (grant.revoked_at) return "revoked";
  return Date.parse(grant.expires_at) <= now ? "expired" : "active";
}

/** "ChatGPT (Alice)": the client's name and the person who connected it; what every list calls a connection. */
export function connectionLabel(grant: Pick<OAuthGrant, "client_name" | "display_name">): string {
  return `${grant.client_name ?? "Unknown app"} (${grant.display_name})`;
}
