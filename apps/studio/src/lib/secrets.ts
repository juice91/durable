// Tenant secrets (/api/v1/secrets). Values are write-only: PUT sends one, nothing ever returns it,
// and Studio never stores, logs or echoes a typed value (errors here are built from the response's
// code, never from the request body). A secret is referenced elsewhere as `secret:<name>`.
import { refusedMessage } from "./access";
import { ApiError, apiHeaders, BASE_URL } from "./api";

/** A managed MCP server whose environment refers to a secret. */
export interface SecretUser {
  server_id: string;
  name: string;
}

/** A workflow reached through a sub-workflow step or a workflow tool. */
export interface SecretVia {
  workflow_id: string;
  name: string;
  version: number;
}

export type SecretUsageKind = "agent" | "workflow" | "mcp_server" | "connection" | "webhook_trigger" | "oauth_client";

/** A resource that refers to a secret, as the caller may see it. */
export interface SecretUsage {
  kind: SecretUsageKind;
  id: string;
  name: string;
  archived: boolean;
  /** Agents and workflows only: where the reference is. */
  draft?: boolean;
  versions?: number[];
  latest_version?: number | null;
  via?: SecretVia[];
}

/** One secret an agent or workflow uses (its draft and latest published version). */
export interface UsedSecret {
  name: string;
  /** Whether such a secret is stored; null when the caller may not read it. */
  exists: boolean | null;
  draft: boolean;
  published: boolean;
  latest_version: number | null;
  via: SecretVia[];
}

export interface SecretInfo {
  name: string;
  created_at: string;
  updated_at: string;
  /** Managed servers referencing the secret (absent on older APIs: treat as none). */
  used_by?: SecretUser[];
  /** Absent on older APIs. */
  tags?: string[];
  /** The three below come with `listSecrets({ usages: true })`. */
  unused?: boolean;
  incomplete?: boolean;
  usages?: SecretUsage[];
}

const NAME_INVALID = "Secret names use lowercase letters, digits and dashes, starting with a letter.";
const NOT_FOUND = "That secret no longer exists.";
const NAME_TAKEN = "secret_name_taken";
const TAG_INVALID = "Tags are a word or key:value in lowercase letters, digits, '_', '.' or '-': at most 64 characters each, 16 per secret.";

async function errorFor(response: Response): Promise<ApiError> {
  let code = "";
  let servers: SecretUser[] = [];
  let connections: string[] = [];
  try {
    const data = await response.json();
    const refused = await refusedMessage(response.status, data);
    if (refused) return new ApiError(response.status, refused);
    const detail = data?.detail ?? data;
    code = typeof data?.code === "string" ? data.code : typeof detail === "string" ? detail : String(detail?.code ?? "");
    const listed = detail?.servers ?? data?.servers;
    if (Array.isArray(listed)) servers = listed.filter((item: unknown): item is SecretUser => typeof (item as SecretUser)?.name === "string");
    const held: unknown = detail?.connections ?? data?.connections;
    if (Array.isArray(held)) connections = held.map((item) => (item as { name?: unknown })?.name).filter((name): name is string => typeof name === "string");
  } catch {
    // Not JSON: fall through to the status.
  }
  if (code === NAME_TAKEN) return Object.assign(new ApiError(response.status, "A secret with that name already exists."), { apiCode: code });
  if (connections.length) {
    return new ApiError(response.status, `Still used by connection ${connections.join(", ")}. Take it out of those connections first.`);
  }
  if (code === "secret_in_use" || response.status === 409) {
    const names = servers.map((server) => server.name).join(", ");
    return new ApiError(response.status, names ? `Still used by ${names}. Change those servers first.` : "Still used by an MCP server. Change those servers first.");
  }
  if (code === "secret_tag_invalid") return new ApiError(response.status, TAG_INVALID);
  if (code === "secret_name_invalid" || (response.status === 422 && !code)) return new ApiError(response.status, NAME_INVALID);
  if (code === "secret_not_found" || response.status === 404) return new ApiError(response.status, NOT_FOUND);
  return new ApiError(response.status, `The secret could not be saved (HTTP ${response.status}); try again.`);
}

async function call(path: string, init: RequestInit = {}, root = "/secrets"): Promise<Response> {
  const response = await fetch(`${BASE_URL}/api/v1${root}${path}`, {
    ...init,
    cache: "no-store",
    headers: { "Content-Type": "application/json", ...apiHeaders() },
  });
  if (!response.ok) throw await errorFor(response);
  return response;
}

export async function listSecrets({ usages = false }: { usages?: boolean } = {}): Promise<SecretInfo[]> {
  return (await call(usages ? "?usages=true" : "")).json();
}

/** `putSecret` with `createOnly` found the name in use: nothing was written. */
export function isNameTaken(reason: unknown): boolean {
  return reason instanceof ApiError && reason.apiCode === NAME_TAKEN;
}

/**
 * Create or replace a secret's value, or with `createOnly` only create it. Returns the ids of managed
 * servers restarted to pick it up.
 */
export async function putSecret(name: string, value: string, tags?: string[], { createOnly = false }: { createOnly?: boolean } = {}): Promise<{ restarted: string[] }> {
  // Tags left out are kept by the server.
  const body = JSON.stringify({ value, ...(tags?.length ? { tags } : {}), ...(createOnly ? { create_only: true } : {}) });
  const response = await call(`/${encodeURIComponent(name)}`, { method: "PUT", body });
  if (response.status === 204) return { restarted: [] };
  try {
    const data = await response.json();
    return { restarted: Array.isArray(data?.restarted) ? data.restarted.map(String) : [] };
  } catch {
    return { restarted: [] };
  }
}

/** Replace a secret's tags; its value is not touched. */
export async function setSecretTags(name: string, tags: string[]): Promise<{ name: string; tags: string[] }> {
  return (await call(`/${encodeURIComponent(name)}/tags`, { method: "PUT", body: JSON.stringify({ tags }) })).json();
}

/** The secrets an agent's or a workflow's draft and latest version use. */
export async function secretsUsed(kind: "agent" | "workflow", id: string, signal?: AbortSignal): Promise<{ secrets: UsedSecret[] }> {
  return (await call(`/${encodeURIComponent(id)}/secrets-used`, { signal }, `/${kind}s`)).json();
}

/** The tags typed into a field: separated by commas or spaces (the server checks each). */
export function parseTags(text: string): string[] {
  return text.split(/[\s,]+/).filter(Boolean);
}

/** 204; an unknown name is 404 and one still used by a server is 409 (thrown). */
export async function deleteSecret(name: string): Promise<void> {
  await call(`/${encodeURIComponent(name)}`, { method: "DELETE" });
}

/** The reference form agents and MCP headers use. */
export function secretRef(name: string): string {
  return `secret:${name}`;
}
