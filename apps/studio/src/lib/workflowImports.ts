// Importing an n8n or Dify file (docs/workflows/import.md).
//
// POST /api/v1/workflow-imports/preview {content, file_name?}                  -> ImportPreview (creates nothing)
// POST /api/v1/workflow-imports {content, file_name?, attest: true, source?, session_id?, secrets?, email_defaults?}
//                                                                              -> CreatedImport (new drafts)
// A secret value of the file never comes to the browser: the preview's session keeps it on the server.
// GET  /api/v1/workflow-imports                                                -> {items: [PastImport]}
import { apiErrorFromResponse, apiHeaders, BASE_URL } from "./api";

/** The server's own cap on a file. */
export const MAX_IMPORT_BYTES = 2 * 1024 * 1024;

export type ImportOutcome = "lossless" | "needs_setup" | "partial" | "rejected";

export interface ImportReport {
  outcome: ImportOutcome;
  open_items: { code: string; step_id: string; source_node_type: string }[];
  required_secrets: { reference: string; used_by: string[]; hint: string }[];
  required_connections: { kind: "connected_account" | "mcp_server" | "knowledge_base"; service: string; used_by: string[] }[];
  warnings: { code: string; step_id: string | null; source_node_type: string | null; detail: string | null }[];
  /** The agents whose instructions came from the file. */
  review: string[];
  /** The references a person chose to store or reuse. */
  bound_secrets?: { reference: string; used_by: string[] }[];
  /** The workflow inputs that stand for an address of the file (never the address). */
  email_inputs?: { key: string; input: string; workflow: number; step_id: string | null; source_node_type: string; has_default: boolean }[];
}

export interface ImportPreview {
  source: { format: "n8n" | "dify"; file_name: string };
  workflows: { name: string; steps: unknown[] }[];
  agents: { id: string; name: string }[];
  suggested: string[];
  report: ImportReport;
  /** The literal secrets found: where, and a suggested name. Never a value. */
  secrets: { key: string; name: string; node: string; field: string; hint: string; used_by: string[] }[];
  emails: { key: string; input: string; workflow: number; node: string; field: string; address?: string }[];
  can_store_secrets: boolean;
  session_id: string | null;
}

/** One secret the person ticked: `value` is what they typed in place of the file's. */
export interface SecretDecision {
  key: string;
  name: string;
  reuse?: boolean;
  value?: string;
}

export interface ImportChoices {
  session_id?: string | null;
  secrets?: SecretDecision[];
  email_defaults?: string[];
}

export const SECRET_NAME = /^[a-z][a-z0-9_.-]{0,63}$/;

export interface CreatedImport {
  id: string;
  secrets?: { stored: string[]; reused: string[] };
  workflows: { workflow_id: string; slug: string; name: string }[];
  agents: { agent_id: string; slug: string; name: string; source_id: string }[];
  suggested: string[];
  report: ImportReport;
}

export interface PastImport {
  id: string;
  format: "n8n" | "dify";
  file_name: string;
  source_url: string | null;
  attested_by: string;
  workflow_ids: string[];
  agent_ids: string[];
  created_at: string;
}

export interface ImportFile {
  content: string;
  file_name: string;
}

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${BASE_URL}/api/v1/workflow-imports${path}`, { ...init, headers: { "Content-Type": "application/json", ...apiHeaders() } });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as T;
}

export const previewImport = (file: ImportFile, signal?: AbortSignal): Promise<ImportPreview> =>
  call<ImportPreview>("/preview", { method: "POST", body: JSON.stringify(file), signal });

export function createImport(file: ImportFile, source: string, choices: ImportChoices = {}): Promise<CreatedImport> {
  const { session_id, secrets = [], email_defaults = [] } = choices;
  const body = {
    ...file, attest: true, ...(source ? { source } : {}), ...(session_id ? { session_id } : {}),
    ...(secrets.length ? { secrets } : {}), ...(email_defaults.length ? { email_defaults } : {}),
  };
  return call<CreatedImport>("", { method: "POST", body: JSON.stringify(body) });
}

export async function listImports(signal?: AbortSignal): Promise<PastImport[]> {
  return (await call<{ items: PastImport[] }>("", { signal })).items;
}

export const OUTCOME_TEXT: Record<ImportOutcome, string> = {
  lossless: "Converted",
  needs_setup: "Converted, needs setup",
  partial: "Partly converted",
  rejected: "Nothing converts",
};

/** A report code in words ("code_node" -> "code node"). */
export const codeText = (code: string): string => code.replace(/_/g, " ");

/** The warnings whose code alone does not say what to check. */
export const WARNING_TEXT: Record<string, string> = {
  lost_write_stops_run: "If this write is sent and no clear answer comes back, the run stops for a person to check, even with continue on error.",
};

// Asking the Architect to resolve an imported workflow's open items.
// POST /api/v1/workflows/{id}/import-resolution {complete}  -> ImportResolutionState (202)
// GET  /api/v1/workflows/{id}/import-resolution             -> ImportResolutionState (404 not_imported)

export type ResolutionOutcome = "resolved" | "needs_person" | "not_possible";

export interface ToolProposal {
  name: string;
  purpose: string;
  input_schema: Record<string, unknown>;
  output_schema: Record<string, unknown>;
  auth: "secret" | "connected_account" | "none";
  side_effects: "read" | "write" | "external_post";
  replaces_nodes: string[];
  gap: string | null;
  alternatives_rejected: { name: string; why: string }[];
}

export interface OpenImportItem {
  id: string;
  kind: "todo" | "secret" | "connection";
  step_ids: string[];
  source_node_type: string | null;
  reason: string | null;
  service: string | null;
  reference: string | null;
  hint: string | null;
}

export interface ResolutionItem extends OpenImportItem {
  outcome: ResolutionOutcome;
  summary: string;
  change: string | null;
  route: string | null;
  gap: string | null;
  proposal: ToolProposal | null;
  note: string | null;
}

export interface ImportResolution {
  id: string;
  run_id: string;
  run_status: string | null;
  status: "running" | "completed" | "failed";
  complete: boolean;
  items: ResolutionItem[];
  widens: string[];
  changed: boolean;
  error: string | null;
}

export interface ImportResolutionState {
  workflow_id: string;
  open_items: OpenImportItem[];
  original: unknown;
  draft: unknown;
  resolution: ImportResolution | null;
}

async function resolutionCall(workflowId: string, init: RequestInit = {}): Promise<ImportResolutionState> {
  const response = await fetch(`${BASE_URL}/api/v1/workflows/${encodeURIComponent(workflowId)}/import-resolution`, {
    ...init, headers: { "Content-Type": "application/json", ...apiHeaders() },
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as ImportResolutionState;
}

export const getImportResolution = (workflowId: string, signal?: AbortSignal): Promise<ImportResolutionState> =>
  resolutionCall(workflowId, { signal });

export const askArchitect = (workflowId: string, complete: boolean): Promise<ImportResolutionState> =>
  resolutionCall(workflowId, { method: "POST", body: JSON.stringify({ complete }) });

export const ASK_LABEL = "Ask the Architect to resolve open items";

export const RESOLUTION_OUTCOME_TEXT: Record<ResolutionOutcome, string> = {
  resolved: "Resolved",
  needs_person: "Needs a person",
  not_possible: "Not possible yet",
};

export const AUTH_TEXT: Record<ToolProposal["auth"], string> = {
  secret: "A stored secret", connected_account: "A connected account", none: "None",
};

export const SIDE_EFFECT_TEXT: Record<ToolProposal["side_effects"], string> = {
  read: "Reads only", write: "Writes", external_post: "Posts outside the platform",
};

/** A fenced block whose fence the content cannot close. */
function fenced(value: unknown): string {
  const body = JSON.stringify(value, null, 2);
  const longest = Math.max(2, ...(body.match(/`+/g) ?? []).map((run) => run.length));
  const fence = "`".repeat(longest + 1);
  return `${fence}json\n${body}\n${fence}`;
}

/** The proposal's words are a model's: one line each, with mentions, links and markup made inert. */
const plain = (text: string): string =>
  text.replace(/\s+/g, " ").trim().replace(/[\\`*_[\]<>#|!]/g, "\\$&").replace(/@/g, "@\u200b");

/** A proposal as a Markdown issue, for the clipboard. Nothing is sent anywhere. */
export function proposalMarkdown(item: ResolutionItem, proposal: ToolProposal): string {
  return [
    `## Tool proposal: ${plain(proposal.name)}`,
    "",
    plain(proposal.purpose),
    "",
    `- Authentication: ${AUTH_TEXT[proposal.auth]}`,
    `- Side effects: ${SIDE_EFFECT_TEXT[proposal.side_effects]}`,
    `- Replaces imported nodes: ${(proposal.replaces_nodes.length ? proposal.replaces_nodes : [item.source_node_type ?? item.id]).map(plain).join(", ")}`,
    `- Declared platform gap: ${proposal.gap ? plain(proposal.gap) : "none"}`,
    "",
    "### Input schema",
    fenced(proposal.input_schema),
    "",
    "### Output schema",
    fenced(proposal.output_schema),
    "",
    "### Alternatives rejected",
    ...(proposal.alternatives_rejected.length
      ? proposal.alternatives_rejected.map((a) => `- ${plain(a.name)}: ${plain(a.why)}`)
      : ["- none stated"]),
    "",
  ].join("\n");
}
