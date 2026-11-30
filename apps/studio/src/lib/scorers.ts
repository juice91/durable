// Reusable scorers (W2.3): `/scorers` CRUD, an agent's attachments (`/agents/{id}/scorers`), and the
// `score` events the worker records on a run (read through the run's events).
import { apiErrorFromResponse, apiHeaders, BASE_URL } from "./api";
import { revisionKey, track, trackAll, writeResource } from "./revisions";
import { listEvents } from "./runs";

export const SCORER_KINDS = ["contains", "regex", "schema_valid", "field_equals", "max_cost", "llm_judge"] as const;
export type ScorerKind = (typeof SCORER_KINDS)[number];

export const SCORER_KIND_LABELS: Record<ScorerKind, string> = {
  contains: "Contains text",
  regex: "Matches regex",
  schema_valid: "Valid against the output schema",
  field_equals: "Field equals",
  max_cost: "Max cost",
  llm_judge: "LLM judge",
};

export const DEFAULT_JUDGE_MAX_TOKENS = 512;

export type ScorerEvaluator =
  | { kind: "contains"; value: string; case_sensitive?: boolean }
  | { kind: "regex"; pattern: string; negate?: boolean; field?: string }
  | { kind: "schema_valid"; json_schema?: Record<string, unknown> | null }
  | { kind: "field_equals"; path: string; value: unknown }
  | { kind: "max_cost"; usd: string | number }
  | {
      kind: "llm_judge";
      rubric: string;
      model: { provider: string; name: string };
      include_input?: boolean;
      pass_threshold?: number | null;
      max_tokens?: number;
    };

/** The judge's settings in a form, next to the rubric. */
export interface JudgeForm {
  /** `provider:name`. */
  model: string;
  maxTokens: string;
  includeInput: boolean;
  passThreshold: string;
}

/** The daily limit on live judge calls and cost, and today's use (`GET /scorers/judge-budget`). */
export interface JudgeBudget {
  daily_call_limit: number;
  daily_cost_limit_usd: string | null;
  calls_today: number;
  cost_today_usd: string;
  resets_at: string;
}

export interface ReusableScorer {
  id: string;
  name: string;
  description: string | null;
  evaluator: ScorerEvaluator;
  /** The agents the scorer is attached to. */
  agent_ids: string[];
  created_at: string;
  updated_at: string;
  /** The optimistic-concurrency token (`ETag`); see revisions.ts. */
  revision?: number;
}

export interface AttachedScorer {
  id: string;
  name: string;
  evaluator: ScorerEvaluator;
  sampling_rate: number;
}

/** The `score` run event's data. */
export interface ScoreEvent {
  seq: number;
  ts: string;
  scorer: string;
  scorer_id: string;
  score: number | null;
  passed: boolean;
  reason: string | null;
  /** An LLM judge the daily cap refused: nothing was judged, and the run can be scored again. */
  skipped?: boolean;
  /** An LLM judge's model and the cost of its call (null: no price). */
  model_id?: string;
  cost_usd?: string | null;
}

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${BASE_URL}${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", ...apiHeaders(init.headers || {}) },
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response.status === 204 ? (undefined as T) : ((await response.json()) as T);
}

export async function listReusableScorers(signal?: AbortSignal): Promise<ReusableScorer[]> {
  return trackAll((await call<{ items: ReusableScorer[] }>("/api/v1/scorers", { signal })).items, (s) => revisionKey.scorer(s.id));
}

export function getJudgeBudget(signal?: AbortSignal): Promise<JudgeBudget> {
  return call<JudgeBudget>("/api/v1/scorers/judge-budget", { signal });
}

export function createScorer(body: { name: string; description?: string | null; evaluator: ScorerEvaluator }): Promise<ReusableScorer> {
  return call("/api/v1/scorers", { method: "POST", body: JSON.stringify(body) });
}

export function getScorer(id: string): Promise<ReusableScorer> {
  return call<ReusableScorer>(`/api/v1/scorers/${encodeURIComponent(id)}`).then((scorer) => track(revisionKey.scorer(id), scorer));
}

/** Change a scorer. Sends the revision this tab last read as `If-Match`; a stale one throws ConflictError (412). */
export function updateScorer(id: string, body: { name?: string; description?: string | null; evaluator?: ScorerEvaluator }): Promise<ReusableScorer> {
  return writeResource(revisionKey.scorer(id), (headers) =>
    call<ReusableScorer>(`/api/v1/scorers/${encodeURIComponent(id)}`, { method: "PATCH", headers, body: JSON.stringify(body) }));
}

export function deleteScorer(id: string): Promise<void> {
  return call(`/api/v1/scorers/${encodeURIComponent(id)}`, { method: "DELETE" });
}

export async function listAgentScorers(agentId: string, signal?: AbortSignal): Promise<AttachedScorer[]> {
  return (await call<{ items: AttachedScorer[] }>(`/api/v1/agents/${encodeURIComponent(agentId)}/scorers`, { signal })).items;
}

export async function attachScorer(agentId: string, scorerId: string, samplingRate = 1): Promise<AttachedScorer[]> {
  const path = `/api/v1/agents/${encodeURIComponent(agentId)}/scorers/${encodeURIComponent(scorerId)}`;
  return (await call<{ items: AttachedScorer[] }>(path, { method: "PUT", body: JSON.stringify({ sampling_rate: samplingRate }) })).items;
}

export function detachScorer(agentId: string, scorerId: string): Promise<void> {
  return call(`/api/v1/agents/${encodeURIComponent(agentId)}/scorers/${encodeURIComponent(scorerId)}`, { method: "DELETE" });
}

/** The run's `score` events (written by the worker after the run), oldest first. */
export async function listRunScores(runId: string, signal?: AbortSignal): Promise<ScoreEvent[]> {
  const events = await listEvents(runId, undefined, signal);
  const scores: ScoreEvent[] = [];
  for (const event of events) {
    if ((event.type as string) !== "score") continue;
    const data = event.data as Record<string, unknown>;
    scores.push({
      seq: event.seq,
      ts: event.ts,
      scorer: String(data.scorer ?? ""),
      scorer_id: String(data.scorer_id ?? ""),
      score: typeof data.score === "number" ? data.score : null,
      passed: data.passed === true,
      reason: typeof data.reason === "string" ? data.reason : null,
      ...(data.skipped === true ? { skipped: true } : {}),
      ...(typeof data.model_id === "string" ? { model_id: data.model_id } : {}),
      ...(typeof data.cost_usd === "string" ? { cost_usd: data.cost_usd } : {}),
    });
  }
  return scores;
}

export type ScoreRunErrorCode = "run_not_finished" | "already_scored";

/** A refused score request (409) with a sentence a viewer can read. */
export class ScoreRunError extends Error {
  constructor(public code: ScoreRunErrorCode, message: string) {
    super(message);
    this.name = "ScoreRunError";
  }
}

const SCORE_RUN_MESSAGES: Record<ScoreRunErrorCode, string> = {
  run_not_finished: "This run has not finished. Only completed runs can be scored.",
  already_scored: "Every selected scorer has already scored this run.",
};

/** The 409 code in a response body: `detail` as a string or as an object's `error` / `code`. */
function conflictCode(body: unknown): ScoreRunErrorCode | null {
  const detail = body && typeof body === "object" ? (body as { detail?: unknown }).detail : null;
  const candidates = [detail, detail && typeof detail === "object" ? (detail as { error?: unknown; code?: unknown }).error : null, detail && typeof detail === "object" ? (detail as { code?: unknown }).code : null];
  for (const value of candidates) {
    if (value === "run_not_finished" || value === "already_scored") return value;
  }
  return null;
}

/**
 * Ask the worker to score a completed run with these scorers now (`POST /runs/{id}/score`, 202).
 * Scorers that already scored the run are skipped by the API (a partial request still resolves);
 * the scores arrive later as `score` events (`listRunScores`). Throws ScoreRunError for the two 409s.
 */
export async function scoreRun(runId: string, scorerIds: string[]): Promise<void> {
  const response = await fetch(`${BASE_URL}/api/v1/runs/${encodeURIComponent(runId)}/score`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...apiHeaders() },
    body: JSON.stringify({ scorer_ids: scorerIds }),
  });
  if (response.ok) return;
  if (response.status === 409) {
    const code = conflictCode(await response.clone().json().catch(() => null));
    if (code) throw new ScoreRunError(code, SCORE_RUN_MESSAGES[code]);
  }
  throw await apiErrorFromResponse(response);
}

/** The evaluator as a short line for lists. */
export function describeEvaluator(evaluator: ScorerEvaluator): string {
  switch (evaluator.kind) {
    case "contains": return `contains “${evaluator.value}”`;
    case "regex": return `${evaluator.negate ? "must not match" : "matches"} /${evaluator.pattern}/${evaluator.field ? ` in ${evaluator.field}` : ""}`;
    case "schema_valid": return "valid against the output schema";
    case "field_equals": return `${evaluator.path} equals ${JSON.stringify(evaluator.value)}`;
    case "max_cost": return `costs at most $${evaluator.usd}`;
    case "llm_judge": return `judged by ${evaluator.model.provider}:${evaluator.model.name}, at most ${evaluator.max_tokens ?? DEFAULT_JUDGE_MAX_TOKENS} answer tokens`;
  }
}

const FIELD_PATH = /^[A-Za-z0-9_-]{1,64}(\.[A-Za-z0-9_-]{1,64}){0,15}$/;

/** A form's fields as an evaluator, or an error message. */
export function evaluatorFromForm(
  kind: ScorerKind,
  primary: string,
  secondary: string,
  regex: { negate?: boolean; field?: string } = {},
  judge?: JudgeForm,
): ScorerEvaluator | string {
  const text = primary.trim();
  switch (kind) {
    case "contains": return text ? { kind, value: primary, case_sensitive: false } : "Enter the text to look for.";
    case "regex": {
      if (!text) return "Enter a pattern.";
      const field = (regex.field ?? "").trim();
      if (field && !FIELD_PATH.test(field)) return "The field path is dot-separated names (letters, digits, _ or -), at most 16.";
      return { kind, pattern: text, ...(regex.negate ? { negate: true } : {}), ...(field ? { field } : {}) };
    }
    case "schema_valid": return { kind };
    case "max_cost": return Number(text) > 0 ? { kind, usd: text } : "Enter a cost above zero, in USD.";
    case "llm_judge": {
      if (!text) return "Enter a rubric.";
      const separator = (judge?.model ?? "").indexOf(":");
      if (!judge || separator < 1 || separator === judge.model.length - 1) return "Choose a judge model.";
      const maxTokens = Number(judge.maxTokens);
      if (!Number.isInteger(maxTokens) || maxTokens < 64 || maxTokens > 4096) return "Max answer tokens is a whole number from 64 to 4096.";
      const threshold = judge.passThreshold.trim() ? Number(judge.passThreshold) : null;
      if (threshold !== null && !(threshold >= 0 && threshold <= 1)) return "The pass threshold must be between 0 and 1.";
      return {
        kind,
        rubric: primary,
        model: { provider: judge.model.slice(0, separator), name: judge.model.slice(separator + 1) },
        include_input: judge.includeInput,
        max_tokens: maxTokens,
        ...(threshold === null ? {} : { pass_threshold: threshold }),
      };
    }
    case "field_equals": {
      if (!text) return "Enter the field path.";
      try {
        return { kind, path: text, value: JSON.parse(secondary) as unknown };
      } catch {
        return "The value must be JSON (for example \"ok\", 3 or true).";
      }
    }
  }
}
