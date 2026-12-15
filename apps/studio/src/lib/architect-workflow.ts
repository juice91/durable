// The Architect page's workflow side (Architect milestone, Task 8): the restricted workflow format the
// form edits, the drafter and save routes, the client-side preview compile and the mapping of a 422 onto
// the step row that owns the problem. The agent side lives in `architect.ts`.
//
// POST /api/v1/architect/draft-workflow {description, current?}  -> {spec, assumptions, dropped, run_id, model}
// GET /api/v1/architect/workflows/{id}  -> {id, workflow_id, version, revision, archived, spec} (the draft, for the form);
//   404 for a workflow without an Architect id, 422 not_editable when the restricted format cannot say the draft.
// POST /api/v1/architect/workflows {spec, expected_version?, expected_revision?, publish}
//   -> {id, workflow_id, version, revision, published, warnings}; 409 revision_mismatch {current_revision, latest_version}
// Errors are flat `{detail, code, ...}`: 409 version_mismatch {latest_version}; 422 agent_not_allowed,
// tool_not_allowed, unknown_placeholder, placeholder_not_whole_value, parallel_needs_following_step,
// workflow_invalid, reserved_id; draft: 422 draft_invalid {raw, problems}, 502 draft_failed, 504 draft_timeout.
import { refusedMessage } from "./access";
import { apiHeaders, BASE_URL } from "./api";
import type { PublishWarning } from "@/components/agents/agentCapabilities";
import type { WorkflowSpec, WorkflowStep } from "./workflows";

export const MAX_WORKFLOW_STEPS = 8;
export const MIN_BRANCHES = 2;
export const MAX_BRANCHES = 4;

// ------------------------------------------------------------------------------ restricted format

export interface WfAgentStep {
  kind: "agent";
  id: string;
  /** An Architect-made agent's id (slug). */
  agent: string;
  /** Exactly one of `prompt` and `input`; the form edits a prompt, an `input` object as JSON. */
  prompt?: string | null;
  input?: Record<string, unknown> | null;
  next?: string | null;
}

export interface WfParallelStep {
  kind: "parallel";
  id: string;
  branches: WfBranch[];
}

export interface WfToolStep {
  kind: "tool";
  id: string;
  tool: string;
  params: Record<string, unknown>;
  next?: string | null;
  on_error?: "fail" | "continue";
}

/** One tool of a registered MCP server (`server` is its name in the options; absent until somebody chooses it). */
export interface WfMcpToolStep {
  kind: "mcp_tool";
  id: string;
  server?: string | null;
  tool: string;
  params: Record<string, unknown>;
  next?: string | null;
  on_error?: "fail" | "continue";
}

/** Exactly one of `duration` (seconds or ISO 8601) and `until` (a time with an offset). */
export interface WfSleepStep {
  kind: "sleep";
  id: string;
  duration?: unknown;
  until?: unknown;
  next?: string | null;
}

/** Run another published workflow as a child run (`workflow` is its id in the options). */
export interface WfCallStep {
  kind: "workflow";
  id: string;
  workflow: string;
  params: Record<string, unknown>;
  version?: number | null;
  on_error?: "fail" | "continue";
  next?: string | null;
  /** How long to wait for the child (seconds or ISO 8601), or `deadline`; "continue" goes to `timeout_next`. */
  timeout?: number | string | Record<string, unknown>;
  deadline?: string | Record<string, unknown>;
  on_timeout?: "fail" | "continue";
  timeout_next?: string;
}

export interface WfBranchStep {
  kind: "branch";
  id: string;
  cases: { when: unknown; next: string }[];
  default: string;
}

/** The steps of one iteration, in the same format; `start` is the first step when absent. */
export interface WfBody {
  start?: string | null;
  steps: WfStep[];
}

interface WfLoopFields {
  id: string;
  body: WfBody;
  next?: string | null;
}

export interface WfForeachStep extends WfLoopFields {
  kind: "foreach";
  /** A list: a whole-value placeholder or `{"$ref": ...}`. */
  items: string | Record<string, unknown>;
  max_items: number;
  concurrency?: number;
  on_item_error?: "fail" | "collect";
}

/** Exactly one of `while` and `until`. */
export interface WfWhileStep extends WfLoopFields {
  kind: "loop";
  while?: Record<string, unknown> | null;
  until?: Record<string, unknown> | null;
  max_iterations: number;
  on_max_iterations?: "fail" | "exit";
  state?: Record<string, unknown> | null;
  carry?: Record<string, unknown> | null;
}

/** A wait for a person: exactly one of `timeout` and `deadline`. */
interface WfWaitFields {
  id: string;
  prompt: string;
  timeout?: number | string | Record<string, unknown> | null;
  deadline?: string | Record<string, unknown> | null;
  timeout_next?: string | null;
  next?: string | null;
}

export interface WfApprovalStep extends WfWaitFields {
  kind: "approval";
  on_timeout?: "fail" | "continue" | "approve" | "reject";
}

export interface WfInputStep extends WfWaitFields {
  kind: "input";
  resume_schema: Record<string, unknown>;
  on_timeout?: "fail" | "continue" | "default";
  default_data?: Record<string, unknown> | null;
}

/** An unfinished part of an imported workflow: it saves, and the workflow cannot be published while it remains. */
export interface WfTodoStep {
  kind: "todo";
  id: string;
  source_node_type: string;
  reason: string;
  next?: string | null;
}

/** One step a parallel step runs. */
export type WfBranch = WfAgentStep | WfToolStep | WfMcpToolStep | WfSleepStep | WfCallStep | WfTodoStep;

export type WfStep =
  | WfAgentStep
  | WfParallelStep
  | WfToolStep
  | WfMcpToolStep
  | WfSleepStep
  | WfCallStep
  | WfBranchStep
  | WfForeachStep
  | WfWhileStep
  | WfApprovalStep
  | WfInputStep
  | WfTodoStep;

/** The placeholder tool a todo step compiles to. */
export const TODO_TOOL_ID = "import.todo";

export interface WfSpec {
  name: string;
  id?: string | null;
  description: string;
  input_description: string;
  /** The workflow's own input schema; absent or null: one text, described by `input_description`. */
  input_schema?: Record<string, unknown> | null;
  /** The form has no field for it: carried, so a save keeps it. */
  output_schema?: Record<string, unknown> | null;
  /** How long one run may live (seconds or ISO 8601), when a draft set it. */
  max_run_duration?: number | string | null;
  steps: WfStep[];
}

/** What the form needs from GET /architect/options. */
export interface WfOptions {
  /** `integration`: the outside service a tool is for, listed apart. */
  tools: { id: string; title: string; description?: string; requires_approval?: boolean; integration?: string | null }[];
  agents: { id: string; name: string }[];
  /** The registered MCP servers and their tools, for an MCP tool step (a server's `id` is its name). */
  mcp_servers?: { id: string; name: string; tools: string[] }[];
  /** The published workflows a workflow step may run. */
  workflows?: { id: string; name: string; published_version: number }[];
}

/** One item of GET /architect `agents` (what the form needs of it). */
export interface WfAgentListItem {
  /** The slug a step names. */
  id: string;
  /** The row id, for a link to the agent page. */
  agent_id?: string;
  name: string;
  versions?: number;
  archived?: boolean;
}

export interface WfSaved {
  id: string;
  workflow_id: string;
  version: number | null;
  /** The draft's revision after the save. */
  revision?: number;
  published: boolean;
  warnings: PublishWarning[];
  /** With `publishAgents`: the agents published with the workflow. */
  published_agents?: { agent_id: string; slug: string | null; name: string; version: number; warnings?: PublishWarning[] }[];
}

export interface WfDraftResult {
  spec: WfSpec;
  assumptions: string[];
  dropped: { kind: string; id: string }[];
  run_id: string;
  model: string | null;
}

/** An Architect-made workflow as the form edits it: its draft in the restricted format. */
export interface WfLoaded {
  /** The slug. */
  id: string;
  workflow_id: string;
  /** The latest published version (null: never published). */
  version: number | null;
  revision: number;
  archived: boolean;
  spec: WfSpec;
}

export const PLACEHOLDER_INPUT = "{{input}}";
export const PLACEHOLDER_PREVIOUS = "{{previous}}";

export function emptySpec(): WfSpec {
  return { name: "", id: null, description: "", input_description: "The text to work on.", steps: [] };
}

/** A step id not yet used in `steps` (branches included): step_1, step_2, ... */
export function nextStepId(steps: readonly WfStep[], base = "step"): string {
  const used = new Set(allStepIds(steps));
  for (let n = 1; ; n += 1) {
    if (!used.has(`${base}_${n}`)) return `${base}_${n}`;
  }
}

/** The steps inside a step: a parallel step's branches or a loop's body. */
function nestedSteps(step: WfStep): readonly WfStep[] {
  if (step.kind === "parallel") return step.branches;
  if (step.kind === "foreach" || step.kind === "loop") return step.body?.steps ?? [];
  return [];
}

export function allStepIds(steps: readonly WfStep[]): string[] {
  return steps.flatMap((step) => [step.id, ...allStepIds(nestedSteps(step))]);
}

/** The slugs of the agents the steps run, at any depth, each once. */
export function referencedAgents(steps: readonly WfStep[]): string[] {
  const found = steps.flatMap((step) => (step.kind === "agent" ? [step.agent] : referencedAgents(nestedSteps(step))));
  return [...new Set(found.filter(Boolean))];
}

export function newStep(kind: WfStep["kind"], steps: readonly WfStep[], defaultAgent = ""): WfStep {
  if (kind === "tool") return { kind, id: nextStepId(steps, "tool"), tool: "", params: {} };
  if (kind === "mcp_tool") return { kind, id: nextStepId(steps, "mcp"), tool: "", params: {} };
  if (kind === "workflow") return { kind, id: nextStepId(steps, "call"), workflow: "", params: {} };
  if (kind === "sleep") return { kind, id: nextStepId(steps, "wait"), duration: "PT1H" };
  if (kind === "approval") return { kind, id: nextStepId(steps, "approve"), prompt: "", timeout: "P1D" };
  if (kind === "input") {
    return { kind, id: nextStepId(steps, "ask"), prompt: "", timeout: "P1D", resume_schema: { type: "object", properties: { answer: { type: "string" } }, required: ["answer"] } };
  }
  if (kind === "foreach" || kind === "loop") {
    const id = nextStepId(steps, kind === "foreach" ? "each" : "repeat");
    const inner = nextStepId(steps, "body");
    if (kind === "foreach") {
      return { kind, id, items: PLACEHOLDER_PREVIOUS, max_items: 10, body: { steps: [{ kind: "agent", id: inner, agent: defaultAgent, input: { item: { $ref: `loop.${id}.item` } } }] } };
    }
    return { kind, id, until: { op: "exists", left: { $ref: `steps.${inner}.output` } }, max_iterations: 3, body: { steps: [{ kind: "agent", id: inner, agent: defaultAgent, prompt: PLACEHOLDER_INPUT }] } };
  }
  if (kind === "parallel") {
    const first = nextStepId(steps, "branch");
    const second = nextStepId([...steps, { kind: "agent", id: first, agent: "", prompt: "" }], "branch");
    return {
      kind,
      id: nextStepId(steps, "parallel"),
      branches: [
        { kind: "agent", id: first, agent: defaultAgent, prompt: PLACEHOLDER_INPUT },
        { kind: "agent", id: second, agent: defaultAgent, prompt: PLACEHOLDER_INPUT },
      ],
    };
  }
  return { kind: "agent", id: nextStepId(steps, "step"), agent: defaultAgent, prompt: steps.length === 0 ? PLACEHOLDER_INPUT : PLACEHOLDER_PREVIOUS };
}

// ------------------------------------------------------------------------------ editable rows

/** A parallel branch as the form edits it: an agent with a prompt field by field, any other step as JSON. */
export type WfBranchRow =
  | { key: string; id: string; agent: string; prompt: string; text?: undefined }
  | { key: string; id: string; text: string; agent?: undefined; prompt?: undefined };

type WaitRest = Pick<WfInputStep, "deadline" | "timeout_next" | "next" | "default_data"> & { on_timeout?: string };

/** A step as the form edits it: nested values are JSON text until saved. `rest` holds the fields the form does not
 *  edit, kept for the save. */
export type WfRow =
  | { key: string; kind: "agent"; id: string; agent: string; prompt: string; next?: string | null }
  | { key: string; kind: "parallel"; id: string; branches: WfBranchRow[] }
  | { key: string; kind: "tool"; id: string; tool: string; paramsText: string; rest?: Pick<WfToolStep, "next" | "on_error"> }
  | { key: string; kind: "mcp_tool"; id: string; server: string; tool: string; paramsText: string; rest: Pick<WfMcpToolStep, "next" | "on_error"> }
  | { key: string; kind: "workflow"; id: string; workflow: string; paramsText: string; rest: Pick<WfCallStep, "version" | "on_error" | "next" | "timeout" | "deadline" | "on_timeout" | "timeout_next"> }
  /** `value` is the duration or the time as typed; a $ref or $template stays JSON text. */
  | { key: string; kind: "sleep"; id: string; mode: "duration" | "until"; value: string; next?: string | null }
  | { key: string; kind: "foreach"; id: string; items: string; maxItems: string; bodyText: string; rest: Pick<WfForeachStep, "concurrency" | "on_item_error" | "next"> }
  | { key: string; kind: "loop"; id: string; mode: "while" | "until"; conditionText: string; maxIterations: string; bodyText: string; rest: Pick<WfWhileStep, "on_max_iterations" | "state" | "carry" | "next"> }
  | { key: string; kind: "approval"; id: string; prompt: string; timeout: string; rest: WaitRest }
  | { key: string; kind: "input"; id: string; prompt: string; timeout: string; schemaText: string; rest: WaitRest }
  | { key: string; kind: "todo"; id: string; step: WfTodoStep }
  /** A step the form has no fields for (a branch step, an agent step with an input object), edited as JSON. */
  | { key: string; kind: "json"; id: string; stepKind: WfStep["kind"]; text: string };

let rowSeq = 0;
const rowKey = () => `row-${(rowSeq += 1)}`;

const pretty = (value: unknown) => JSON.stringify(value, null, 2);

function paramsText(params: Record<string, unknown> | undefined): string {
  return Object.keys(params ?? {}).length === 0 ? "" : pretty(params);
}

/** A value as the form shows it: text as it is, anything else as JSON. */
function valueText(value: unknown): string {
  return typeof value === "string" ? value : value === undefined || value === null ? "" : JSON.stringify(value);
}

function branchRow(step: WfBranch): WfBranchRow {
  if ((step.kind ?? "agent") === "agent" && "agent" in step && typeof step.prompt === "string") {
    return { key: rowKey(), id: step.id, agent: step.agent, prompt: step.prompt };
  }
  return { key: rowKey(), id: step.id, text: pretty(step) };
}

export function rowsFromSteps(steps: readonly WfStep[]): WfRow[] {
  return steps.map((step): WfRow => {
    const key = rowKey();
    switch (step.kind) {
      case "agent":
        if (typeof step.prompt !== "string") return { key, kind: "json", id: step.id, stepKind: step.kind, text: pretty(step) };
        return { key, kind: "agent", id: step.id, agent: step.agent, prompt: step.prompt, ...(step.next != null ? { next: step.next } : {}) };
      case "sleep": {
        const mode = step.until !== undefined && step.until !== null ? "until" : "duration";
        return { key, kind: "sleep", id: step.id, mode, value: valueText(step[mode]), ...(step.next != null ? { next: step.next } : {}) };
      }
      case "tool": {
        const { kind, id, tool, params, ...rest } = step;
        return { key, kind, id, tool, paramsText: paramsText(params), rest };
      }
      case "mcp_tool": {
        const { kind, id, server, tool, params, ...rest } = step;
        return { key, kind, id, server: server ?? "", tool, paramsText: paramsText(params), rest };
      }
      case "workflow": {
        const { kind, id, workflow, params, ...rest } = step;
        return { key, kind, id, workflow, paramsText: paramsText(params), rest };
      }
      case "foreach": {
        const { kind, id, items, max_items, body, ...rest } = step;
        return { key, kind, id, items: valueText(items), maxItems: String(max_items), bodyText: pretty(body), rest };
      }
      case "loop": {
        const { kind, id, while: whileCondition, until, max_iterations, body, ...rest } = step;
        const mode = whileCondition ? "while" : "until";
        return { key, kind, id, mode, conditionText: pretty(whileCondition ?? until ?? {}), maxIterations: String(max_iterations), bodyText: pretty(body), rest };
      }
      case "approval": {
        const { kind, id, prompt, timeout, ...rest } = step;
        return { key, kind, id, prompt, timeout: valueText(timeout), rest };
      }
      case "input": {
        const { kind, id, prompt, timeout, resume_schema, ...rest } = step;
        return { key, kind, id, prompt, timeout: valueText(timeout), schemaText: pretty(resume_schema), rest };
      }
      case "todo":
        return { key, kind: "todo", id: step.id, step };
      case "parallel":
        return { key, kind: "parallel", id: step.id, branches: step.branches.map(branchRow) };
      default:
        return { key, kind: "json", id: step.id, stepKind: step.kind, text: pretty(step) };
    }
  });
}

export interface RowsResult {
  steps: WfStep[];
  /** Row (or branch) key -> message, for text that is not the JSON its field takes. */
  errors: Record<string, string>;
}

/** The restricted steps of the rows. Text that is not what its field takes becomes an empty value and an error. */
export function stepsFromRows(rows: readonly WfRow[]): RowsResult {
  const errors: Record<string, string> = {};
  const object = (text: string, key: string, what: string): Record<string, unknown> => {
    try {
      const parsed: unknown = JSON.parse(text);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed as Record<string, unknown>;
      errors[key] = `${what} must be a JSON object.`;
    } catch {
      errors[key] = `${what}: this is not valid JSON.`;
    }
    return {};
  };
  /** A duration or a list as typed: a number of seconds, a JSON object ($ref, $template), or the text itself. */
  const value = (text: string, key: string, numbers: boolean): unknown => {
    const trimmed = text.trim();
    if (numbers && /^\d+$/.test(trimmed)) return Number(trimmed);
    if (trimmed.startsWith("{") && !trimmed.startsWith("{{")) return object(trimmed, key, "The value");
    return trimmed;
  };
  const params = (text: string, key: string) => (text.trim() ? object(text, key, "Parameters") : {});
  const steps = rows.map((row): WfStep => {
    switch (row.kind) {
      case "agent":
        return { kind: "agent", id: row.id, agent: row.agent, prompt: row.prompt, ...(row.next != null ? { next: row.next } : {}) };
      case "sleep":
        return { kind: "sleep", id: row.id, [row.mode]: value(row.value, row.key, row.mode === "duration"), ...(row.next != null ? { next: row.next } : {}) };
      case "parallel":
        return {
          kind: "parallel",
          id: row.id,
          branches: row.branches.map((b): WfBranch =>
            b.text === undefined
              ? { kind: "agent", id: b.id, agent: b.agent, prompt: b.prompt }
              : ({ ...object(b.text, b.key, "The branch"), id: b.id } as unknown as WfBranch),
          ),
        };
      case "tool":
        return { kind: "tool", id: row.id, tool: row.tool, params: params(row.paramsText, row.key), ...row.rest };
      case "mcp_tool":
        return { kind: "mcp_tool", id: row.id, ...(row.server ? { server: row.server } : {}), tool: row.tool, params: params(row.paramsText, row.key), ...row.rest };
      case "workflow":
        return { kind: "workflow", id: row.id, workflow: row.workflow, params: params(row.paramsText, row.key), ...row.rest };
      case "foreach":
        return {
          kind: "foreach", id: row.id, items: value(row.items, row.key, false) as string, max_items: Number(row.maxItems),
          body: object(row.bodyText, row.key, "The body") as unknown as WfBody, ...row.rest,
        };
      case "loop":
        return {
          kind: "loop", id: row.id, [row.mode]: object(row.conditionText, row.key, "The condition"), max_iterations: Number(row.maxIterations),
          body: object(row.bodyText, row.key, "The body") as unknown as WfBody, ...row.rest,
        };
      case "approval":
      case "input": {
        const wait = row.timeout.trim() ? { timeout: value(row.timeout, row.key, true) as string } : {};
        if (row.kind === "approval") return { kind: "approval", id: row.id, prompt: row.prompt, ...wait, ...row.rest } as WfApprovalStep;
        return { kind: "input", id: row.id, prompt: row.prompt, ...wait, resume_schema: object(row.schemaText, row.key, "The schema"), ...row.rest } as WfInputStep;
      }
      case "todo":
        return { ...row.step, id: row.id };
      default:
        return { ...object(row.text, row.key, "The step"), id: row.id } as unknown as WfStep;
    }
  });
  return { steps, errors };
}

// ------------------------------------------------------------------------------ placeholders

/** The placeholders a step may use: {{input}}, {{previous}} when a step before it left one, and {{steps.<id>}} for
 *  every earlier step (a parallel step's branches count; the parallel step itself and body steps do not). */
export function placeholdersFor(steps: readonly WfStep[], index: number): string[] {
  const out = [PLACEHOLDER_INPUT];
  const before = steps.slice(0, index);
  // A sleep step and an approval step are never {{previous}}.
  const last = before.filter((step) => step.kind !== "sleep" && step.kind !== "approval").pop();
  if (last && last.kind !== "parallel" && last.kind !== "branch") out.push(PLACEHOLDER_PREVIOUS);
  for (const step of before) {
    if (step.kind === "parallel") out.push(...step.branches.map((b) => `{{steps.${b.id}}}`));
    else if (step.kind !== "branch") out.push(`{{steps.${step.id}}}`);
  }
  return out;
}

// ------------------------------------------------------------------------------ preview compile

export interface Preview {
  spec: WorkflowSpec;
  /** Rules the API would refuse (a parallel step with nothing after it). */
  problems: { stepId: string; message: string }[];
}

/** The workflow the restricted format compiles to, for the graph preview only (the API compiles the saved
 *  one): steps run in order unless one names a next, a parallel step forks its branches and joins at the next
 *  step (so it cannot be last), and a loop holds its body. Agent ids show the agent's slug. Pure. */
export function compilePreview(spec: Pick<WfSpec, "name" | "description" | "steps">): Preview {
  const problems: Preview["problems"] = [];
  const graph = (list: readonly WfStep[]): WorkflowStep[] => {
    const out: WorkflowStep[] = [];
    list.forEach((step, i) => {
      const following = i + 1 < list.length ? list[i + 1].id : null;
      if (step.kind === "parallel") {
        if (following === null) problems.push({ stepId: step.id, message: "A parallel step joins at the step after it, so it cannot be the last step." });
        out.push({ id: step.id, type: "parallel", branches: step.branches.map((b) => b.id), join: following ?? "" });
        for (const branch of step.branches) out.push(one(branch, null));
      } else {
        out.push(one(step, following));
      }
    });
    return out;
  };
  const one = (step: WfStep, following: string | null): WorkflowStep => {
    const named = "next" in step ? step.next : undefined;
    const next = named === "end" ? null : (named ?? following);
    const branchNext = following === null && named === undefined ? null : next;
    const timed = "timeout_next" in step && step.timeout_next ? { on_timeout: "continue" as const, timeout_next: step.timeout_next } : {};
    const body = (loop: WfForeachStep | WfWhileStep) => {
      const steps = loop.body?.steps ?? [];
      return { start: loop.body?.start ?? steps[0]?.id ?? "", steps: graph(steps) };
    };
    switch (step.kind) {
      case "tool":
        return { id: step.id, type: "tool", tool_id: step.tool || "(choose a tool)", input: {}, next: branchNext };
      case "mcp_tool":
        return { id: step.id, type: "mcp_tool", ...(step.server ? { server: step.server } : {}), tool: step.tool || "(choose a tool)", input: {}, next: branchNext };
      case "workflow":
        return { id: step.id, type: "workflow", workflow_id: step.workflow || "(choose a workflow)", version: step.version ?? null, input: {}, next: branchNext, ...timed };
      case "sleep": {
        const when = step.until !== undefined ? { until: step.until as string } : { duration: step.duration as string };
        return { id: step.id, type: "sleep", ...when, next: branchNext };
      }
      case "todo":
        return { id: step.id, type: "tool", tool_id: TODO_TOOL_ID, input: {}, next: branchNext };
      case "branch":
        return { id: step.id, type: "branch", cases: (step.cases ?? []).map((c) => ({ ...c, next: c.next })), default: step.default } as WorkflowStep;
      case "foreach":
        return { id: step.id, type: "foreach", items: (typeof step.items === "string" ? { $ref: "input" } : step.items), max_items: step.max_items, body: body(step), next } as unknown as WorkflowStep;
      case "loop":
        return { id: step.id, type: "loop", ...(step.while ? { while: step.while } : { until: step.until }), max_iterations: step.max_iterations, body: body(step), next } as unknown as WorkflowStep;
      case "approval":
      case "input":
        return {
          id: step.id, type: step.kind, prompt: step.prompt, ...(step.timeout != null ? { timeout: step.timeout } : { deadline: step.deadline }),
          ...(step.kind === "input" ? { resume_schema: step.resume_schema } : {}), next, ...timed,
        } as unknown as WorkflowStep;
      default:
        return { id: step.id, type: "agent", agent_id: ("agent" in step && step.agent) || "(choose an agent)", input: {}, next: branchNext };
    }
  };
  return {
    spec: {
      spec_version: 1,
      name: spec.name || "Workflow",
      description: spec.description,
      input_schema: { type: "object", properties: { input: { type: "string" } }, required: ["input"] },
      steps: graph(spec.steps),
      start: spec.steps[0]?.id ?? "",
    },
    problems,
  };
}

// ------------------------------------------------------------------------------ errors

export class ArchitectApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public code: string | null = null,
    public body: Record<string, unknown> = {},
  ) {
    super(message);
    this.name = "ArchitectApiError";
  }

  get latestVersion(): number | null {
    return typeof this.body.latest_version === "number" ? this.body.latest_version : null;
  }

  get currentRevision(): number | null {
    return typeof this.body.current_revision === "number" ? this.body.current_revision : null;
  }

  get problems(): string[] {
    return Array.isArray(this.body.problems) ? this.body.problems.map(String) : [];
  }

  get raw(): string | null {
    return typeof this.body.raw === "string" ? this.body.raw : null;
  }

  /** A pydantic 422's `detail` items, when the API refused the shape itself. */
  get locations(): { loc: (string | number)[]; msg: string }[] {
    const detail = this.body.detail;
    if (!Array.isArray(detail)) return [];
    return detail.map((e: { loc?: unknown; msg?: unknown }) => ({
      loc: Array.isArray(e.loc) ? e.loc.filter((p): p is string | number => typeof p === "string" || typeof p === "number") : [],
      msg: String(e.msg ?? ""),
    }));
  }
}

async function call(path: string, body?: unknown): Promise<unknown> {
  const response = await fetch(`${BASE_URL}${path}`, {
    method: body === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json", ...apiHeaders() },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  let data: Record<string, unknown> = {};
  try {
    data = await response.json();
  } catch {
    // not JSON: keep the status fallback
  }
  if (!response.ok) {
    const detail = data.detail;
    const said = typeof detail === "string" ? detail : Array.isArray(detail) ? detail.map((e: { msg?: unknown }) => String(e.msg ?? "")).join(", ") : `HTTP ${response.status}`;
    const message = (await refusedMessage(response.status, data)) ?? said;
    throw new ArchitectApiError(response.status, message, typeof data.code === "string" ? data.code : null, data);
  }
  return data;
}

/** "Fill in the form": one drafter run. `current` makes it an edit of that definition. */
export async function draftWorkflow(description: string, current?: WfSpec | null): Promise<WfDraftResult> {
  const body: Record<string, unknown> = { description };
  if (current && current.steps.length > 0 && current.name) body.current = toApiSpec(current);
  return (await call("/api/v1/architect/draft-workflow", body)) as WfDraftResult;
}

/** The draft of an Architect-made workflow, by slug or row id. */
export async function readWorkflowForm(ref: string): Promise<WfLoaded> {
  return (await call(`/api/v1/architect/workflows/${encodeURIComponent(ref)}`)) as WfLoaded;
}

/** Save the draft, or save and publish. `expectedVersion` is the latest version the page last saw (null: none);
 *  `expectedRevision` the revision of the draft it read or last wrote (absent or null: not compared).
 *  `publishAgents`: going live also publishes the step agents that have no published version. */
export async function saveWorkflow(spec: WfSpec, opts: { publish: boolean; expectedVersion: number | null; expectedRevision?: number | null; publishAgents?: boolean }): Promise<WfSaved> {
  const body: Record<string, unknown> = { spec: toApiSpec(spec), publish: opts.publish };
  if (opts.publish && opts.publishAgents) body.publish_agents = true;
  if (opts.expectedVersion !== null) body.expected_version = opts.expectedVersion;
  if (opts.expectedRevision != null) body.expected_revision = opts.expectedRevision;
  const saved = (await call("/api/v1/architect/workflows", body)) as WfSaved;
  return { ...saved, warnings: Array.isArray(saved.warnings) ? saved.warnings : [] };
}

/** The spec as the API takes it: an empty id is left out. */
export function toApiSpec(spec: WfSpec): Record<string, unknown> {
  const out: Record<string, unknown> = {
    name: spec.name.trim(),
    description: spec.description,
    input_description: spec.input_description,
    steps: spec.steps.map((step) => {
      if ((step.kind === "tool" || step.kind === "mcp_tool" || step.kind === "workflow") && Object.keys(step.params ?? {}).length === 0) {
        const { params: _none, ...rest } = step;
        return rest;
      }
      return step;
    }),
  };
  if (spec.id && spec.id.trim()) out.id = spec.id.trim();
  if (spec.input_schema) out.input_schema = spec.input_schema;
  if (spec.output_schema) out.output_schema = spec.output_schema;
  if (spec.max_run_duration != null && spec.max_run_duration !== "") out.max_run_duration = spec.max_run_duration;
  return out;
}

// ------------------------------------------------------------------------------ which row owns a problem

export interface StepProblems {
  /** Step or branch id -> messages. */
  byStep: Record<string, string[]>;
  /** What no step owns (name, id, reserved id, workflow_invalid ...). */
  general: string[];
}

type WfLeaf = WfAgentStep | WfToolStep | WfMcpToolStep | WfSleepStep | WfCallStep;

/** The rows that own a matching step: the step itself, a parallel branch, or the loop whose body holds it. */
function findStepIds(steps: readonly WfStep[], match: (s: WfLeaf) => boolean): string[] {
  const holds = (step: WfStep): boolean => (nestedSteps(step).length > 0 ? nestedSteps(step).some(holds) : match(step as WfLeaf));
  const ids: string[] = [];
  for (const step of steps) {
    if (step.kind === "parallel") ids.push(...step.branches.filter(holds).map((b) => b.id));
    else if (holds(step)) ids.push(step.id);
  }
  return ids;
}

/** Sort one refusal onto the step rows that own it. `agent_not_allowed: <slug>` lands on the steps that run
 *  that agent, `tool_not_allowed: <id>` on the tool steps with it, `unknown_placeholder: {{x}}` on the steps
 *  whose prompt or params use it, `placeholder_not_whole_value: param 'k'` on the tool step with that param,
 *  `parallel_needs_following_step` on the last step; a pydantic 422 by its `loc`. Anything else is general. */
export function problemsFor(error: ArchitectApiError, spec: WfSpec): StepProblems {
  const result: StepProblems = { byStep: {}, general: [] };
  const add = (ids: string[], message: string) => {
    if (ids.length === 0) result.general.push(message);
    for (const id of ids) (result.byStep[id] ??= []).push(message);
  };
  const steps = spec.steps;
  const message = error.message;
  const locations = error.locations;
  if (locations.length > 0) {
    for (const { loc, msg } of locations) {
      const at = loc.indexOf("steps");
      const index = at >= 0 && typeof loc[at + 1] === "number" ? (loc[at + 1] as number) : -1;
      const step = steps[index];
      if (!step) {
        result.general.push(`${loc.filter((p) => p !== "body" && p !== "spec").join(".")}: ${msg}`);
        continue;
      }
      const branchAt = loc.indexOf("branches");
      const branch = step.kind === "parallel" && branchAt >= 0 && typeof loc[branchAt + 1] === "number" ? step.branches[loc[branchAt + 1] as number] : undefined;
      add([branch?.id ?? step.id], msg);
    }
    return result;
  }
  const [head, ...rest] = message.split(": ");
  const detail = rest.join(": ");
  switch (error.code ?? head) {
    case "agent_not_allowed": {
      const slug = detail.trim();
      add(findStepIds(steps, (s) => s.kind === "agent" && s.agent === slug), `The agent "${slug}" is not available to workflows: it must be an Architect-made agent that is not archived.`);
      break;
    }
    case "agent_not_published": {
      // A draft may name a draft agent; going live needs every agent to have a published version.
      const named = Array.isArray(error.body.agents) ? (error.body.agents as { id?: string | null; name?: string }[]) : [];
      for (const agent of named) {
        const label = agent.id ?? agent.name ?? "";
        add(findStepIds(steps, (s) => s.kind === "agent" && s.agent === agent.id), `The agent "${label}" has no published version yet: tick "Publish these agents too", or publish it first, then go live.`);
      }
      if (named.length === 0) result.general.push(message);
      break;
    }
    case "workflow_not_allowed": {
      const id = detail.trim();
      add(findStepIds(steps, (s) => s.kind === "workflow" && s.workflow === id), `The workflow "${id}" is not offered here: it must be published and not archived.`);
      break;
    }
    case "tool_not_allowed": {
      const id = detail.trim();
      add(findStepIds(steps, (s) => s.kind === "tool" && s.tool === id), `The tool "${id}" is not offered here.`);
      break;
    }
    case "mcp_tool_not_allowed": {
      const ref = detail.trim();
      add(findStepIds(steps, (s) => s.kind === "mcp_tool" && `${s.server}/${s.tool}` === ref), `The MCP tool "${ref}" is not offered here: the server must be enabled and list the tool.`);
      break;
    }
    case "unknown_placeholder": {
      const token = /\{\{[^{}]*\}\}/.exec(detail)?.[0];
      add(
        token ? findStepIds(steps, (s) => JSON.stringify(s).includes(token)) : [],
        message.replace(/^unknown_placeholder: /, "Unknown placeholder: "),
      );
      break;
    }
    case "placeholder_not_whole_value": {
      const param = /param '([^']+)'/.exec(detail)?.[1];
      add(param ? findStepIds(steps, (s) => (s.kind === "tool" || s.kind === "mcp_tool" || s.kind === "workflow") && param in (s.params ?? {})) : [], "A parameter that uses a placeholder must be exactly that one placeholder, nothing else.");
      break;
    }
    case "parallel_needs_following_step": {
      const last = steps[steps.length - 1];
      add(last && last.kind === "parallel" ? [last.id] : [], "A parallel step joins at the step after it, so it cannot be the last step.");
      break;
    }
    default:
      result.general.push(message);
  }
  return result;
}
