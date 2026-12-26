// Architect client (/api/v1/architect/*) and the pure form helpers the Architect page uses.
// Errors from these routes are flat `{detail, code, ...}`; ArchitectError keeps `code` and the rest.
import { refusedMessage } from "./access";
import { apiHeaders, ApiError, BASE_URL, type BotSection } from "./api";
import type { SupervisionValue } from "@/components/agents/supervision";

export interface CreatedItem {
  /** The slug. */
  id: string;
  /** The row id (agents list items). */
  agent_id?: string;
  /** The row id (workflow list items). */
  workflow_id?: string;
  name: string;
  versions: number;
  latest_created_via: string | null;
  draft: boolean;
  archived: boolean;
}

export interface ArchitectState {
  seeded: boolean;
  choose_model: boolean;
  architect_agent_id: string | null;
  drafter_agent_id: string | null;
  model: string | null;
  agents: CreatedItem[];
  workflows: CreatedItem[];
}

export type ArchitectToolCategory = "general" | "content" | "knowledge" | "integrations" | "people" | "workflow" | "unsafe";

export interface ArchitectToolOption {
  id: string;
  title: string;
  /** What the model reads: long. */
  description: string;
  requires_approval: boolean;
  /** One line for pickers. */
  summary?: string;
  category?: ArchitectToolCategory;
  /** A `workflow` tool only works as a workflow tool step: no agent is offered it. */
  usable_in?: "agent" | "workflow" | "both";
  /** The outside service the tool is for; null or absent: a general tool. */
  integration?: string | null;
}

export interface ArchitectOptions {
  tools: ArchitectToolOption[];
  mcp_servers: { id: string; name: string; tools: string[] }[];
  knowledge_bases: { id: string; name: string }[];
  models: { id: string; provider: string; capabilities: { image: boolean; pdf: boolean; source: string } }[];
  agents: { id: string; name: string }[];
  /** Published workflows the caller may run: what `workflow_tools` can name (`id`: the slug, else the uuid). */
  workflows?: { id: string; name: string; published_version: number }[];
  default_model: string | null;
}

export interface ArchitectWorkflowTool {
  workflow: string;
  name?: string | null;
  description?: string | null;
  mode?: "wait" | "background";
}

export interface ArchitectAgentSpec {
  name: string;
  id?: string;
  description?: string;
  instructions: string;
  model?: string;
  tools?: string[];
  mcp_tools?: { server: string; tool: string }[];
  knowledge_bases?: string[];
  workflow_tools?: ArchitectWorkflowTool[];
  memory?: boolean;
  model_settings?: { temperature?: number; max_tokens?: number };
  /** The form has no fields for these four: it carries them, so a draft or a save keeps them. null: not stated. */
  output_schema?: Record<string, unknown> | null;
  /** How the model gives the `output_schema` answer; null keeps what the stored draft has. */
  output_mode?: "tool" | "native" | "prompted" | null;
  /** The Bot mark; null keeps what the stored draft has. */
  bot?: BotSection | null;
  /** `spec.supervision`; null keeps what the stored draft has. */
  supervision?: SupervisionValue | null;
  /** `spec.secrets`; null or absent keeps what the stored draft has. */
  secrets?: string[] | null;
  /** `spec.connections`; null or absent keeps what the stored draft has. */
  connections?: string[] | null;
}

export interface DraftResult {
  spec: ArchitectAgentSpec;
  assumptions: string[];
  dropped: { kind: string; id: string }[];
  run_id: string;
  model: string;
}

export interface SaveWarning {
  code: string;
  path: string;
  message: string;
}

export interface SaveResult {
  id: string;
  agent_id: string;
  version: number;
  published: boolean;
  warnings: SaveWarning[];
}

export class ArchitectError extends ApiError {
  /** The API's `code` ("choose_model", "version_mismatch", "tool_not_allowed", ...), when it sent one. */
  public code: string | null;
  /** Every other field of the error body (`latest_version`, `tools`, `providers`, `problems`). */
  public extra: Record<string, unknown>;

  constructor(status: number, message: string, code: string | null, extra: Record<string, unknown>) {
    super(status, message);
    this.name = "ArchitectError";
    this.code = code;
    this.extra = extra;
  }
}

async function call<T>(method: "GET" | "POST" | "PUT", path: string, body?: unknown): Promise<T> {
  const response = await fetch(`${BASE_URL}/api/v1/architect${path ? `/${path}` : ""}`, {
    method,
    headers: { "Content-Type": "application/json", ...apiHeaders() },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  if (response.ok) return response.json();
  let message = `HTTP ${response.status}`;
  let code: string | null = null;
  let extra: Record<string, unknown> = {};
  try {
    const data = (await response.json()) as Record<string, unknown>;
    const { detail, code: rawCode, ...rest } = data;
    if (typeof detail === "string") message = detail;
    else if (Array.isArray(detail)) message = detail.map((item) => String((item as { msg?: unknown }).msg ?? "")).join(", ");
    if (typeof rawCode === "string") code = rawCode;
    extra = rest;
    message = (await refusedMessage(response.status, data)) ?? message;
  } catch {
    // Not JSON: keep the status text.
  }
  throw new ArchitectError(response.status, message, code, extra);
}

export const getArchitect = () => call<ArchitectState>("GET", "");
export const getArchitectOptions = () => call<ArchitectOptions>("GET", "options");
/** Idempotent. Rejects with code `choose_model` when no model is available. */
export const seedArchitect = () => call<{ architect_agent_id: string; drafter_agent_id: string; model: string }>("POST", "");
/** Sets the model of the three built-in agents (published as a new version). 422 `model_not_allowed`. */
export const setArchitectModel = (model: string) => call<{ model: string; agent_ids: string[] }>("PUT", "model", { model });
export const draftAgent = (description: string, current?: ArchitectAgentSpec) =>
  call<DraftResult>("POST", "draft", current ? { description, current } : { description });
export const saveAgent = (spec: ArchitectAgentSpec, options: { publish: boolean; expectedVersion?: number | null }) =>
  call<SaveResult>("POST", "agents", {
    spec,
    publish: options.publish,
    ...(options.expectedVersion != null ? { expected_version: options.expectedVersion } : {}),
  });

// ------------------------------------------------------------------------------------- form

type Carried = Pick<ArchitectAgentSpec, "output_schema" | "output_mode" | "bot" | "supervision" | "secrets" | "connections">;

export interface AgentFormValues {
  name: string;
  id: string;
  description: string;
  instructions: string;
  model: string;
  tools: string[];
  mcp_tools: { server: string; tool: string }[];
  knowledge_bases: string[];
  workflow_tools: ArchitectWorkflowTool[];
  memory: boolean;
  temperature: string;
  max_tokens: string;
  carried: Carried;
}

export const EMPTY_FORM: AgentFormValues = {
  name: "",
  id: "",
  description: "",
  instructions: "",
  model: "",
  tools: [],
  mcp_tools: [],
  knowledge_bases: [],
  workflow_tools: [],
  memory: false,
  temperature: "",
  max_tokens: "",
  carried: {},
};

/** The carried keys of a spec that states them. */
function carriedOf({ output_schema, output_mode, bot, supervision, secrets, connections }: Carried): Carried {
  return {
    ...(output_schema ? { output_schema } : {}),
    ...(output_mode ? { output_mode } : {}),
    ...(bot ? { bot } : {}),
    ...(supervision ? { supervision } : {}),
    // Left out (a save then keeps the draft's) unless a drafted spec states it; the page has no field for it.
    ...(secrets ? { secrets } : {}),
    ...(connections ? { connections } : {}),
  };
}

export function specToForm(spec: ArchitectAgentSpec): AgentFormValues {
  return {
    name: spec.name ?? "",
    id: spec.id ?? "",
    description: spec.description ?? "",
    instructions: spec.instructions ?? "",
    model: spec.model ?? "",
    tools: [...(spec.tools ?? [])],
    mcp_tools: (spec.mcp_tools ?? []).map((ref) => ({ ...ref })),
    knowledge_bases: [...(spec.knowledge_bases ?? [])],
    workflow_tools: (spec.workflow_tools ?? []).map((ref) => ({ ...ref })),
    memory: spec.memory === true,
    temperature: spec.model_settings?.temperature == null ? "" : String(spec.model_settings.temperature),
    max_tokens: spec.model_settings?.max_tokens == null ? "" : String(spec.model_settings.max_tokens),
    carried: carriedOf(spec),
  };
}

export function formToSpec(form: AgentFormValues): ArchitectAgentSpec {
  const settings: NonNullable<ArchitectAgentSpec["model_settings"]> = {};
  const temperature = form.temperature.trim();
  const maxTokens = form.max_tokens.trim();
  if (temperature !== "" && Number.isFinite(Number(temperature))) settings.temperature = Number(temperature);
  if (maxTokens !== "" && Number.isFinite(Number(maxTokens))) settings.max_tokens = Math.trunc(Number(maxTokens));
  return {
    name: form.name.trim(),
    ...(form.id.trim() ? { id: form.id.trim() } : {}),
    description: form.description.trim(),
    instructions: form.instructions,
    ...(form.model ? { model: form.model } : {}),
    tools: form.tools,
    mcp_tools: form.mcp_tools,
    knowledge_bases: form.knowledge_bases,
    ...(form.workflow_tools.length > 0 ? { workflow_tools: form.workflow_tools } : {}),
    memory: form.memory,
    ...(Object.keys(settings).length > 0 ? { model_settings: settings } : {}),
    ...form.carried,
  };
}

/** A stored agent spec (provider/name model object, memory config) as a form's spec. */
/** `workflowIds`: row id → allow-list id (the Architect's own workflows have a slug), for `workflow_tools`. */
export function storedSpecToArchitect(
  stored: Record<string, unknown>,
  slug: string,
  workflowIds: ReadonlyMap<string, string> = new Map(),
): ArchitectAgentSpec {
  const model = stored.model as { provider?: string; name?: string } | undefined;
  const output = stored.output as { json_schema?: Record<string, unknown>; mode?: Carried["output_mode"] } | undefined;
  const settings = stored.model_settings as { temperature?: number | null; max_tokens?: number | null } | undefined;
  return {
    name: String(stored.name ?? ""),
    id: slug,
    description: typeof stored.description === "string" ? stored.description : "",
    instructions: String(stored.instructions ?? ""),
    ...(model?.provider && model?.name ? { model: `${model.provider}:${model.name}` } : {}),
    tools: Array.isArray(stored.tools) ? (stored.tools as string[]) : [],
    mcp_tools: Array.isArray(stored.mcp_tools) ? (stored.mcp_tools as { server: string; tool: string }[]) : [],
    // Stored as `{id, ...}`; the restricted format names the id (the API keeps the rest).
    knowledge_bases: Array.isArray(stored.knowledge_bases)
      ? (stored.knowledge_bases as (string | { id: string })[]).map((ref) => (typeof ref === "string" ? ref : ref.id))
      : [],
    ...carriedOf({
      output_schema: output?.json_schema,
      output_mode: output?.mode,
      bot: stored.bot as BotSection | undefined,
      supervision: stored.supervision as SupervisionValue | undefined,
    }),
    ...(Array.isArray(stored.workflow_tools) && stored.workflow_tools.length > 0
      ? {
          workflow_tools: (stored.workflow_tools as { workflow_id: string; name?: string; description?: string; mode?: "wait" | "background" }[]).map(
            ({ workflow_id, name, description, mode }) => ({ workflow: workflowIds.get(workflow_id) ?? workflow_id, ...(name ? { name } : {}), ...(description ? { description } : {}), ...(mode ? { mode } : {}) }),
          ),
        }
      : {}),
    memory: stored.memory != null && stored.memory !== false,
    ...(settings && (settings.temperature != null || settings.max_tokens != null)
      ? { model_settings: { ...(settings.temperature != null ? { temperature: settings.temperature } : {}), ...(settings.max_tokens != null ? { max_tokens: settings.max_tokens } : {}) } }
      : {}),
  };
}

/** The drafter answered with something that is not a form (422 draft_invalid) or its run failed (502 draft_failed). */
export function drafterFailure(reason: unknown): { answer: string | null; problems: string[] } | null {
  if (!(reason instanceof ArchitectError) || (reason.code !== "draft_invalid" && reason.code !== "draft_failed")) return null;
  const text = (value: unknown) => (typeof value === "string" && value.trim() ? value : null);
  return {
    answer: text(reason.extra.raw) ?? text(reason.extra.error),
    problems: Array.isArray(reason.extra.problems) ? reason.extra.problems.map(String) : [],
  };
}
