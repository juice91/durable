/**
 * Agent spec helpers for workflows as tools: the `workflow_tools` key the editor's "Workflows as tools" section
 * writes, its client-side checks and server-error ownership. Wire shapes and limits follow eap_schemas
 * `workflow_tools.py` (`WorkflowToolRef`).
 *
 * Hash stability (the spec contract): the key is left out of the spec while empty, and inside every ref a default is
 * left out (`name`, `description`, `version: "latest"`, `mode: "wait"`, `timeout_seconds: 300`,
 * `max_calls_per_run: 5`).
 */
import type { AgentSpec } from "@/lib/api";
import { AGENT_TOOL_NAME_PATTERN, agentToolsOf } from "./agentTools";

export const MAX_WORKFLOW_TOOLS_PER_AGENT = 8;
export const DEFAULT_WORKFLOW_TIMEOUT_SECONDS = 300;
export const MAX_WORKFLOW_TIMEOUT_SECONDS = 86_400;
export const DEFAULT_WORKFLOW_MAX_CALLS = 5;
export const MAX_WORKFLOW_CALLS_LIMIT = 20;
export const MAX_WORKFLOW_DESCRIPTION_CHARS = 1000;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** One ref as stored: defaults are absent. While typing, a field may hold text the checks flag. */
export interface WorkflowToolRefSpec {
  workflow_id: string;
  name?: string;
  description?: string;
  /** "latest" is left out; a number pins that published version. */
  version?: number | string;
  /** "wait" (return the output) is left out; "background" returns a run reference at once. */
  mode?: "wait" | "background";
  timeout_seconds?: number | string;
  max_calls_per_run?: number | string;
}

export type AgentSpecWithWorkflowTools = AgentSpec & { workflow_tools?: WorkflowToolRefSpec[] };

export function workflowToolsOf(spec: AgentSpec | null | undefined): WorkflowToolRefSpec[] {
  const list = (spec as AgentSpecWithWorkflowTools | null | undefined)?.workflow_tools;
  return Array.isArray(list) ? list : [];
}

/** eap_schemas.workflow_tools.workflow_tool_default_name: the tool name derived from the workflow's name. */
export function defaultWorkflowToolName(workflowName: string | null | undefined, workflowId: string): string {
  const fallback = `workflow_${workflowId.replace(/-/g, "").slice(0, 8)}`;
  let slug = (workflowName ?? "").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  if (!slug) return fallback;
  if (!/^[a-z]/.test(slug)) slug = `workflow_${slug}`;
  slug = slug.slice(0, 41).replace(/_+$/, "");
  return AGENT_TOOL_NAME_PATTERN.test(slug) ? slug : fallback;
}

/** The ref in the API's dump shape: key order of the model, every default and empty text left out. */
export function normalizeWorkflowToolRef(ref: WorkflowToolRefSpec): WorkflowToolRefSpec {
  const out: WorkflowToolRefSpec = { workflow_id: ref.workflow_id };
  if (typeof ref.name === "string" && ref.name !== "") out.name = ref.name;
  if (typeof ref.description === "string" && ref.description.trim() !== "") out.description = ref.description;
  if (ref.version !== undefined && ref.version !== "latest") out.version = ref.version;
  if (ref.mode === "background") out.mode = ref.mode;
  if (ref.timeout_seconds !== undefined && ref.timeout_seconds !== DEFAULT_WORKFLOW_TIMEOUT_SECONDS) out.timeout_seconds = ref.timeout_seconds;
  if (ref.max_calls_per_run !== undefined && ref.max_calls_per_run !== DEFAULT_WORKFLOW_MAX_CALLS) out.max_calls_per_run = ref.max_calls_per_run;
  return out;
}

/** The `workflow_tools` value to write: undefined (key removed) when the list is empty. */
export function workflowToolsValue(list: WorkflowToolRefSpec[]): WorkflowToolRefSpec[] | undefined {
  return list.length > 0 ? list.map(normalizeWorkflowToolRef) : undefined;
}

export interface WorkflowToolProblem {
  /** `list`, or `<index>-<field>` (`workflow_id`, `name`, `version`, `timeout_seconds`, `max_calls_per_run`, `description`). */
  field: string;
  message: string;
}

function intProblem(value: unknown, label: string, min: number, max: number): string | null {
  if (value === undefined) return null;
  if (typeof value !== "number" || !Number.isInteger(value) || value < min || value > max) {
    return `${label} must be a whole number from ${min} to ${max}`;
  }
  return null;
}

/** Problems with `spec.workflow_tools` as the API would refuse them on save (publish adds its own checks). */
export function workflowToolProblems(spec: AgentSpec | null | undefined): WorkflowToolProblem[] {
  const refs = workflowToolsOf(spec);
  const problems: WorkflowToolProblem[] = [];
  if (refs.length > MAX_WORKFLOW_TOOLS_PER_AGENT) problems.push({ field: "list", message: `At most ${MAX_WORKFLOW_TOOLS_PER_AGENT} workflows per agent` });
  const ids = new Set<string>();
  const names = new Set<string>(agentToolsOf(spec).map((ref) => ref.name ?? "").filter(Boolean));
  refs.forEach((ref, index) => {
    const id = typeof ref?.workflow_id === "string" ? ref.workflow_id : "";
    if (!UUID_RE.test(id)) problems.push({ field: `${index}-workflow_id`, message: "Workflow id must be a UUID" });
    else if (ids.has(id.toLowerCase())) problems.push({ field: `${index}-workflow_id`, message: "This workflow is added twice" });
    ids.add(id.toLowerCase());
    if (ref.name !== undefined) {
      if (typeof ref.name !== "string" || !AGENT_TOOL_NAME_PATTERN.test(ref.name)) {
        problems.push({ field: `${index}-name`, message: "Name must start with a lower-case letter and use only a-z, 0-9 and _ (at most 41 characters)" });
      } else if (names.has(ref.name)) problems.push({ field: `${index}-name`, message: "Another tool has this name" });
      else names.add(ref.name);
    }
    if (typeof ref.description === "string" && ref.description.length > MAX_WORKFLOW_DESCRIPTION_CHARS) {
      problems.push({ field: `${index}-description`, message: `Description must be at most ${MAX_WORKFLOW_DESCRIPTION_CHARS} characters` });
    }
    if (ref.version !== undefined && ref.version !== "latest") {
      const version = intProblem(ref.version, "Version", 1, 1_000_000);
      if (version) problems.push({ field: `${index}-version`, message: version });
    }
    const timeout = intProblem(ref.timeout_seconds, "Timeout", 1, MAX_WORKFLOW_TIMEOUT_SECONDS);
    if (timeout) problems.push({ field: `${index}-timeout_seconds`, message: timeout });
    const calls = intProblem(ref.max_calls_per_run, "Max calls", 1, MAX_WORKFLOW_CALLS_LIMIT);
    if (calls) problems.push({ field: `${index}-max_calls_per_run`, message: calls });
  });
  return problems;
}

/** Whether a save or publish message is about workflow tools (the API's publish refusals and the schema's). */
export function isWorkflowToolsError(message: string): boolean {
  return /^(Value error, )?(workflow_tools(\[\d+\])?[.:\s]|workflow tool[ s:]|duplicate workflow tool|at most \d+ workflow tools)/.test(message);
}
