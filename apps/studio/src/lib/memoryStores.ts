// Shared memory stores (docs/memory/shared-memory.md): `/api/v1/memory-stores`. Records are written by agents only:
// this client reads and forgets them. A store's changes carry its revision as `If-Match` (see revisions.ts).
import { apiErrorFromResponse, apiHeaders, BASE_URL } from "./api";
import { abortableSleep, newClientRunId } from "./knowledge";
import { revisionKey, track, trackAll, writeResource } from "./revisions";

export interface MemoryStore {
  id: string;
  name: string;
  description: string | null;
  /** Fixed at creation: every record is embedded with it. */
  embedding_model: string;
  dimensions: number;
  archived: boolean;
  revision: number;
  created_by: string | null;
  created_at: string;
  updated_at: string;
}

/** One record. `content` is text an agent wrote: render it as plain text only. */
export interface MemoryRecord {
  id: string;
  store_id: string;
  subject: string | null;
  content: string;
  valid_from: string;
  invalidated_at: string | null;
  /** The record that replaced this one; null on an inactive record that was forgotten. */
  superseded_by: string | null;
  active: boolean;
  writer_kind: "agent" | "user" | "api_key";
  writer_id: string;
  run_id: string | null;
  conversation_id: string | null;
  turn: number | null;
  /** The end user of the conversation it came from. */
  resource_id: string | null;
  source: string;
  trust: string;
  embedding_model: string;
  created_at: string;
}

export interface MemoryRecordPage {
  items: MemoryRecord[];
  next_cursor: string | null;
}

const ROOT = () => `${BASE_URL}/api/v1/memory-stores`;
const storeUrl = (id: string) => `${ROOT()}/${encodeURIComponent(id)}`;
const recordUrl = (storeId: string, recordId: string) => `${storeUrl(storeId)}/records/${encodeURIComponent(recordId)}`;

async function call<T>(url: string, init: RequestInit & { headers?: Record<string, string> } = {}): Promise<T> {
  const response = await fetch(url, { cache: "no-store", ...init, headers: apiHeaders(init.headers) });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (response.status === 204 ? undefined : await response.json()) as T;
}

const json = (method: string, body: unknown, headers: Record<string, string> = {}) => ({
  method,
  headers: { "Content-Type": "application/json", ...headers },
  body: JSON.stringify(body),
});

export async function listMemoryStores(options: { includeArchived?: boolean; signal?: AbortSignal } = {}): Promise<MemoryStore[]> {
  const query = options.includeArchived ? "?include_archived=true" : "";
  const body = await call<{ items: MemoryStore[] }>(`${ROOT()}${query}`, { signal: options.signal });
  return trackAll(body.items ?? [], (store) => revisionKey.memoryStore(store.id));
}

export async function getMemoryStore(id: string, signal?: AbortSignal): Promise<MemoryStore> {
  return track(revisionKey.memoryStore(id), await call<MemoryStore>(storeUrl(id), { signal }));
}

export async function createMemoryStore(body: { name: string; description: string | null; embedding_model: string }): Promise<MemoryStore> {
  const made = await call<MemoryStore>(ROOT(), json("POST", body));
  return track(revisionKey.memoryStore(made.id), made);
}

/** A stale write throws ConflictError (412). */
export function updateMemoryStore(id: string, changes: { name?: string; description?: string | null }): Promise<MemoryStore> {
  return writeResource(revisionKey.memoryStore(id), (headers) => call<MemoryStore>(storeUrl(id), json("PATCH", changes, headers)));
}

export async function archiveMemoryStore(id: string): Promise<MemoryStore> {
  return track(revisionKey.memoryStore(id), await call<MemoryStore>(`${storeUrl(id)}/archive`, { method: "POST" }));
}

/** Newest first; active records only unless `includeInactive`. */
export function listMemoryRecords(storeId: string, options: { includeInactive?: boolean; cursor?: string | null; limit?: number; signal?: AbortSignal } = {}): Promise<MemoryRecordPage> {
  const query = new URLSearchParams({ limit: String(options.limit ?? 50) });
  if (options.includeInactive) query.set("include_inactive", "true");
  if (options.cursor) query.set("cursor", options.cursor);
  return call<MemoryRecordPage>(`${storeUrl(storeId)}/records?${query.toString()}`, { signal: options.signal });
}

export function getMemoryRecord(storeId: string, recordId: string, signal?: AbortSignal): Promise<MemoryRecord> {
  return call<MemoryRecord>(recordUrl(storeId, recordId), { signal });
}

/** Leaves a tombstone: the record is no longer recalled. Idempotent. */
export function forgetMemoryRecord(storeId: string, recordId: string): Promise<void> {
  return call<void>(recordUrl(storeId, recordId), { method: "DELETE" });
}

// ---------------------------------------------------------------------------------------------
// Recall (the search tester): POST …/recall

/** `k`'s default and maximum: mirrors of eap_schemas.memory (the API is the authority). */
export const DEFAULT_SHARED_RECALL_K = 5;
export const MAX_SHARED_RECALL_K = 20;
/** Mirror of eap_schemas.tools.MAX_SEARCH_QUERY_CHARS. */
export const MAX_RECALL_QUERY_CHARS = 2000;
/** The longest subject the recall route accepts. */
export const MAX_RECALL_SUBJECT_CHARS = 128;
/** The longest the API itself waits for a recall before answering 202 (`wait`). */
const RECALL_WAIT_SECONDS = 15;

export interface MemoryRecallRequest {
  query: string;
  k: number;
  subject?: string;
  /** A version 4 UUID; sent again to follow, or retry, the same recall. Made here when left out. */
  run_id?: string;
}

/** One recalled record. `content` is text an agent wrote: render it as plain text only. */
export interface MemoryHit {
  record_id: string;
  store_id: string;
  store_name: string;
  subject: string | null;
  content: string;
  writer_kind: MemoryRecord["writer_kind"];
  writer_id: string;
  created_at: string;
  trust: string;
  score: number;
  /** The rankings that found it: nearest by embedding, full text. */
  matched: ("semantic" | "text")[];
}

export type MemoryRecallOutcome =
  /** `runId` null: the store holds nothing that could match, so nothing was run. */
  | { status: "completed"; runId: string | null; notice: string; hits: MemoryHit[] }
  | { status: "failed"; runId: string; error: string }
  /** Still running when the polling cap passed. */
  | { status: "running"; runId: string }
  /** 503 `enqueue_failed`: recorded but not started; send it again with this `run_id`. */
  | { status: "not_started"; runId: string; error: string }
  /** 409 `memory_store_archived`. */
  | { status: "archived" };

interface RecallView {
  run_id: string | null;
  status: string;
  notice?: string;
  hits?: MemoryHit[];
  error?: string | null;
}

export interface MemoryRecallOptions {
  /** How long to keep asking after the first 202. */
  pollTimeoutMs?: number;
  pollIntervalMs?: number;
  signal?: AbortSignal;
}

/** One POST: the finished outcome, or null on a 202 (still running). Other refusals throw. */
async function postRecall(url: string, body: MemoryRecallRequest & { run_id: string }, signal?: AbortSignal): Promise<MemoryRecallOutcome | null> {
  const init = json("POST", body);
  const response = await fetch(url, { cache: "no-store", ...init, headers: apiHeaders(init.headers), signal });
  if (!response.ok) {
    const refusal = (await response.clone().json().catch(() => null)) as { code?: unknown } | null;
    const error = await apiErrorFromResponse(response);
    if (response.status === 409 && refusal?.code === "memory_store_archived") return { status: "archived" };
    if (response.status === 503 && refusal?.code === "enqueue_failed") return { status: "not_started", runId: body.run_id, error: error.message };
    throw error;
  }
  const view = (await response.json()) as RecallView;
  if (response.status === 202) return null;
  if (view.status === "completed") return { status: "completed", runId: view.run_id, notice: view.notice ?? "", hits: view.hits ?? [] };
  return { status: "failed", runId: view.run_id ?? body.run_id, error: view.error || "The search failed" };
}

/**
 * Searches a store as an agent's `recall_shared_memory` does (a recorded tool run the worker executes). The API waits up
 * to 15 s; on a 202 the same request is sent again, with its `run_id`, until it ends or `pollTimeoutMs` passes.
 */
export async function recallMemoryStore(storeId: string, request: MemoryRecallRequest, { pollTimeoutMs = 30_000, pollIntervalMs = 1_000, signal }: MemoryRecallOptions = {}): Promise<MemoryRecallOutcome> {
  const body = { ...request, run_id: request.run_id ?? newClientRunId() };
  const url = `${storeUrl(storeId)}/recall`;
  const first = await postRecall(url, body, signal);
  if (first) return first;
  const deadline = Date.now() + pollTimeoutMs;
  while (Date.now() < deadline) {
    await abortableSleep(pollIntervalMs, signal);
    const wait = Math.min(RECALL_WAIT_SECONDS, Math.max(0, Math.ceil((deadline - Date.now()) / 1000)));
    const next = await postRecall(`${url}?wait=${wait}`, body, signal);
    if (next) return next;
  }
  return { status: "running", runId: body.run_id };
}
