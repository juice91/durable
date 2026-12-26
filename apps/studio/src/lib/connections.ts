// Service connections (/api/v1/settings/connections): a named way to reach one outside service, used by
// knowledge-base sources, workflow steps and agents. A connection holds `secret:<name>` references only. The one
// typed value that passes through here is a Test's (`values`): it goes into that request and nowhere else.
import { refusedMessage } from "./access";
import { apiErrorFromResponse, apiHeaders, BASE_URL, type ApiError } from "./api";
import { revisionKey, track, trackAll, writeResource } from "./revisions";

export type ConnectionUserKind = "agent" | "workflow" | "knowledge_source";

/** What uses a connection, as far as the caller may see. */
export interface ConnectionUser {
  kind: ConnectionUserKind;
  id: string;
  name: string;
}

export interface Connection {
  id: string;
  name: string;
  kind: string;
  /** The service it was set up for; never changes. */
  service: string;
  base_url: string | null;
  config: Record<string, unknown>;
  /** logical name -> `secret:<name>` */
  credential_refs: Record<string, string>;
  enabled: boolean;
  last_used_at: string | null;
  last_checked_at: string | null;
  last_status: "ok" | "error" | null;
  last_error_code: string | null;
  created_at: string;
  updated_at: string;
  /** With `listConnections({ usages: true })`: the users the caller may read. */
  used_by?: ConnectionUser[];
  /** Nothing in the tenant uses it, seen or not. */
  unused?: boolean;
  /** The optimistic-concurrency token (`ETag`); see revisions.ts. */
  revision?: number;
}

export interface ServiceField {
  key: string;
  title: string;
  required: boolean;
  help: string | null;
}

/** One entry of `GET /settings/connections/services`. `kind` is null for the custom service: the person picks it. */
export interface ServiceInfo {
  id: string;
  title: string;
  kind: string | null;
  base_url: string | null;
  own_base_url: boolean;
  fields: ServiceField[];
  settings: string[];
  usable_in_steps: boolean;
}

export interface ConnectionBody {
  name: string;
  service: string;
  kind: string;
  base_url?: string;
  config: Record<string, unknown>;
  credential_refs: Record<string, string>;
  enabled: boolean;
}

/** `service` is never patched: the API refuses to change it. */
export type ConnectionPatch = Partial<Pick<ConnectionBody, "name" | "base_url" | "config" | "credential_refs" | "enabled">>;

export interface TestBody {
  service: string;
  kind: string;
  base_url?: string;
  config: Record<string, unknown>;
  credential_refs: Record<string, string>;
  /** Typed, not stored yet: used for this one request. */
  values: Record<string, string>;
}

export interface TestResult {
  ok: boolean;
  status?: number | null;
  error_code: string | null;
}

export interface CheckResult extends TestResult {
  checked_at: string;
}

/** The modes a workflow step and an agent can use (the others serve knowledge-base sync only). */
export const STEP_MODES: readonly string[] = ["none", "api_token", "basic"];
export const CUSTOM_SERVICE = "custom";

export function usableInSteps(connection: Connection, services: readonly ServiceInfo[]): boolean {
  if (!STEP_MODES.includes(connection.kind)) return false;
  const service = services.find((item) => item.id === connection.service);
  return service ? service.usable_in_steps : true;
}

export const refName = (ref: string | undefined): string => (ref?.startsWith("secret:") ? ref.slice("secret:".length) : "");

export const CHECK_CODE_TEXT: Record<string, string> = {
  connection_not_found: "The connection was not found.",
  connection_disabled: "The connection is disabled; enable it first.",
  connection_auth_failed: "The service rejected the credentials.",
  connection_unreachable: "The service could not be reached.",
  connection_response_invalid: "The service answered something unexpected.",
  connection_test_failed: "The service answered with an error.",
  connection_host_refused: "This address is not allowed: it must be an https address on one of the connection's hosts, not on a private network.",
  connection_mode_unsupported: "This way of signing in cannot be tested or used in a workflow step.",
  connection_target_invalid: "The address or settings are incomplete or contradict each other. Check the base URL, hosts and test path.",
  connection_service_mismatch: "The connection belongs to a different service.",
  connection_in_use: "The connection is in use.",
  auth_conflict: "The request sets the same header or parameter as the key.",
  secret_missing: "A stored secret the connection refers to is missing.",
  secret_not_found: "A stored secret the connection refers to is missing.",
  secret_unreadable: "A stored secret cannot be sent as it is (look for line breaks or unusual characters).",
  secret_reserved: "That secret is the client secret of an OAuth client and cannot be used.",
};

export function checkText(code: string | null): string {
  return CHECK_CODE_TEXT[code ?? ""] ?? `The check failed (${code ?? "unknown"}).`;
}

/** A test's or a check's answer in words, with the service's HTTP status when there is one. */
export function resultText({ ok, status, error_code }: TestResult): string {
  const http = typeof status === "number" ? ` (HTTP ${status})` : "";
  const text = ok ? "Connection OK." : checkText(error_code);
  return http ? `${text.replace(/\.$/, "")}${http}.` : text;
}

const REQUEST_CODE_TEXT: Record<string, string> = {
  ...CHECK_CODE_TEXT,
  connection_name_conflict: "A connection with this name already exists.",
  secret_ref_required: "Credentials must be stored secrets; choose a secret name.",
};

/** A refused request, with the response's stable `code` and, for `connection_in_use`, who uses the connection. */
export class ConnectionError extends Error {
  constructor(public status: number, public code: string, message: string, public users: ConnectionUser[] = []) {
    super(message);
    this.name = "ConnectionError";
  }
}

async function failure(response: Response): Promise<ConnectionError | ApiError> {
  // 412 revision_mismatch: a ConflictError, which carries the current connection for the page to reload.
  if (response.status === 412) return apiErrorFromResponse(response);
  let code = "";
  let detail = "";
  let users: ConnectionUser[] = [];
  try {
    const data = await response.json();
    const refused = await refusedMessage(response.status, data);
    if (refused) return new ConnectionError(response.status, "forbidden", refused);
    if (typeof data?.code === "string") code = data.code;
    if (typeof data?.detail === "string") detail = data.detail;
    if (Array.isArray(data?.errors)) {
      users = data.errors.filter((item: unknown): item is ConnectionUser => typeof (item as ConnectionUser)?.name === "string" && typeof (item as ConnectionUser)?.kind === "string");
    }
  } catch {
    // Not JSON: the status text below.
  }
  // The API's messages are fixed text, never built from what was typed.
  const said = detail && response.status < 500 ? detail.slice(0, 300) : "";
  const text = (code === "invalid_request" ? said : REQUEST_CODE_TEXT[code]) || said || `The request failed (HTTP ${response.status}).`;
  return new ConnectionError(response.status, code, text, users);
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${BASE_URL}/api/v1/settings/connections${path}`, {
    ...init,
    cache: "no-store",
    headers: { "Content-Type": "application/json", ...apiHeaders(), ...(init.headers as Record<string, string> | undefined) },
  });
  if (!response.ok) throw await failure(response);
  if (response.status === 204) return undefined as T;
  return response.json();
}

const enc = encodeURIComponent;

export async function listConnections({ usages = false }: { usages?: boolean } = {}): Promise<Connection[]> {
  return trackAll((await request<{ items: Connection[] }>(usages ? "?usages=true" : "")).items, (c) => revisionKey.connection(c.id));
}
export async function listServices(): Promise<ServiceInfo[]> {
  return (await request<{ items: ServiceInfo[] }>("/services")).items;
}
export async function createConnection(body: ConnectionBody): Promise<Connection> {
  const made = await request<Connection>("", { method: "POST", body: JSON.stringify(body) });
  return track(revisionKey.connection(made.id), made);
}
/** Sends the revision this tab last read as `If-Match`; a stale one throws ConflictError (412). */
export const updateConnection = (id: string, body: ConnectionPatch) =>
  writeResource(revisionKey.connection(id), (headers) => request<Connection>(`/${enc(id)}`, { method: "PATCH", headers, body: JSON.stringify(body) }));
export const deleteConnection = (id: string) => request<void>(`/${enc(id)}`, { method: "DELETE" });
export const checkConnection = (id: string) => request<CheckResult>(`/${enc(id)}/check`, { method: "POST" });
/** Try an unsaved connection; nothing is stored. */
export const testConnection = (body: TestBody) => request<TestResult>("/test", { method: "POST", body: JSON.stringify(body) });
