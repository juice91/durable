// What a tool-call card shows besides the call itself: its status and how long it took, read from
// the turn's run events (the call is `tool_call`, or a `model_message` that embeds it; the outcome is
// `tool_result` with `status` "ok", "error" or "no_result").
import type { RunEvent } from "@/lib/runs";
import { parseSources, RETRIEVE_TOOL_NAME, type CitationSource } from "./citations";

/** The run a thread message belongs to (message ids are `<runId>:...`), or null. */
export function messageRunId(messageId: string): string | null {
  const colon = messageId.indexOf(":");
  return colon > 0 ? messageId.slice(0, colon) : null;
}

/** The key of one tool call in the chat's info map: a call id is unique only within its run. */
export function toolCallInfoKey(runId: string, toolCallId: string): string {
  return `${runId}:${toolCallId}`;
}

/** `waiting`: a gated call waits for a person (AC.6); `denied`: denied or timed out, it never ran. */
export type ToolCallStatus = "running" | "waiting" | "ok" | "error" | "no_result" | "denied";

export interface ToolCallInfo {
  status: ToolCallStatus;
  /** Milliseconds from the call event to its result event; null while unknown. */
  durationMs: number | null;
  /**
   * A `retrieve` call's structured sources from its `tool_result` event (`[]` when it returned none,
   * failed, or has no result yet: the turn called retrieve all the same, so a link the model wrote
   * as `[n](url)` is never trusted); absent for every other tool. Citation links in the answer come only from these (RM.16).
   */
  sources?: CitationSource[];
  /** A workflow-tool call (`workflow_tool_started`): the child run, for the card's link and "Waiting on workflow X". */
  workflow?: WorkflowCallInfo;
}

export interface WorkflowCallInfo {
  workflowId: string;
  name: string;
  childRunId: string;
  /** True while a `wait` call has no `workflow_tool_completed` (it may be waiting for a step, an approval or an input). */
  waiting: boolean;
  background: boolean;
  /** A run the Architect started with `control__workflow_run_start`: not a child of the chat's run. */
  started?: { version: number | null };
}

/** The control-plane tool the Architect starts a workflow run with, behind its approval card. */
export const RUN_START_TOOL_NAME = "control__workflow_run_start";

export interface StartedRun {
  toolCallId: string;
  runId: string;
  workflowId: string;
  version: number | null;
}

/** The workflow runs a turn started, from the successful results of its start calls (a refusal holds no run id). */
export function startedRuns(events: readonly RunEvent[]): StartedRun[] {
  const runs: StartedRun[] = [];
  for (const event of events) {
    const { tool_call_id: id, tool_name: name, status, content } = event.data;
    if (event.type !== "tool_result" || name !== RUN_START_TOOL_NAME || status !== "ok") continue;
    if (typeof id !== "string" || !isRecord(content)) continue;
    const { run_id: runId, workflow_id: workflowId, version } = content;
    if (typeof runId !== "string" || !runId || typeof workflowId !== "string" || !workflowId) continue;
    runs.push({ toolCallId: id, runId, workflowId, version: typeof version === "number" ? version : null });
  }
  return runs;
}

function workflowCalls(events: readonly RunEvent[], turnRunning: boolean): Map<string, WorkflowCallInfo> {
  const calls = new Map<string, WorkflowCallInfo>();
  const text = (value: unknown) => (typeof value === "string" ? value : "");
  for (const event of events) {
    const id = event.data.tool_call_id;
    if (typeof id !== "string") continue;
    if (event.type === "workflow_tool_started" && text(event.data.child_run_id) && text(event.data.workflow_id)) {
      const background = event.data.mode === "background";
      calls.set(id, {
        workflowId: text(event.data.workflow_id),
        name: text(event.data.workflow_name) || text(event.data.tool_name),
        childRunId: text(event.data.child_run_id),
        waiting: turnRunning && !background,
        background,
      });
    } else if (event.type === "workflow_tool_completed") {
      const call = calls.get(id);
      if (call) calls.set(id, { ...call, waiting: false });
    }
  }
  for (const run of startedRuns(events)) {
    calls.set(run.toolCallId, { workflowId: run.workflowId, name: "", childRunId: run.runId, waiting: false, background: false, started: { version: run.version } });
  }
  return calls;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function time(ts: string): number | null {
  const value = Date.parse(ts);
  return Number.isNaN(value) ? null : value;
}

/**
 * Status and duration per tool call id. A call without a result is "running" while the turn runs
 * and "no_result" once it has ended.
 */
export function toolCallInfos(events: readonly RunEvent[], turnRunning: boolean): Map<string, ToolCallInfo> {
  const started = new Map<string, number | null>();
  const results = new Map<string, { status: ToolCallStatus; at: number | null; sources?: CitationSource[] }>();
  // Calls of the retrieve tool, known from the call (its result may not have come yet).
  const retrieveCalls = new Set<string>();
  const noteRetrieve = (id: string, name: unknown) => {
    if (name === RETRIEVE_TOOL_NAME) retrieveCalls.add(id);
  };
  for (const event of events) {
    if (event.type === "tool_call" && typeof event.data.tool_call_id === "string") {
      if (!started.has(event.data.tool_call_id)) started.set(event.data.tool_call_id, time(event.ts));
      noteRetrieve(event.data.tool_call_id, event.data.tool_name);
    } else if (event.type === "model_message" && Array.isArray(event.data.tool_calls)) {
      for (const call of event.data.tool_calls) {
        if (isRecord(call) && typeof call.tool_call_id === "string") {
          if (!started.has(call.tool_call_id)) started.set(call.tool_call_id, time(event.ts));
          noteRetrieve(call.tool_call_id, call.tool_name);
        }
      }
    } else if (event.type === "tool_result" && typeof event.data.tool_call_id === "string") {
      const raw = event.data.status;
      const status: ToolCallStatus = raw === "error" ? "error" : raw === "no_result" ? "no_result" : raw === "denied" ? "denied" : "ok";
      const retrieve = event.data.tool_name === RETRIEVE_TOOL_NAME || retrieveCalls.has(event.data.tool_call_id);
      const sources = retrieve ? parseSources(event.data.sources) : undefined;
      results.set(event.data.tool_call_id, { status, at: time(event.ts), ...(sources ? { sources } : {}) });
    }
  }
  // AC.6: a call waiting for approval (no decision yet) is "waiting"; a denied one that has no
  // result yet is "denied" already.
  const awaiting = new Set<string>();
  const refused = new Set<string>();
  for (const event of events) {
    const id = event.data.tool_call_id;
    if (typeof id !== "string") continue;
    if (event.type === "tool_approval_waiting") awaiting.add(id);
    else if (event.type === "tool_approved") awaiting.delete(id);
    else if (event.type === "tool_denied" || event.type === "tool_approval_timed_out") {
      awaiting.delete(id);
      refused.add(id);
    }
  }
  const workflows = workflowCalls(events, turnRunning);
  const infos = new Map<string, ToolCallInfo>();
  const workflowOf = (id: string) => (workflows.has(id) ? { workflow: workflows.get(id) } : {});
  for (const id of new Set([...started.keys(), ...results.keys()])) {
    const result = results.get(id);
    const start = started.get(id) ?? null;
    if (!result) {
      const pending: ToolCallStatus = refused.has(id) ? "denied" : awaiting.has(id) && turnRunning ? "waiting" : turnRunning ? "running" : "no_result";
      infos.set(id, { status: pending, durationMs: null, ...(retrieveCalls.has(id) ? { sources: [] } : {}), ...workflowOf(id) });
      continue;
    }
    const duration = start !== null && result.at !== null && result.at >= start ? result.at - start : null;
    infos.set(id, { status: result.status, durationMs: duration, ...(result.sources ? { sources: result.sources } : {}), ...workflowOf(id) });
  }
  return infos;
}

/** The shared duration format (`lib/format.ts`). */
export { formatDuration } from "@/lib/format";

export const TOOL_STATUS_LABELS: Record<ToolCallStatus, string> = {
  running: "Running",
  waiting: "Waiting for approval",
  denied: "Denied",
  ok: "Done",
  error: "Failed",
  no_result: "No result",
};
