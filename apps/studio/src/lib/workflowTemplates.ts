// The built-in workflow templates.
//
// GET /api/v1/workflow-templates                 -> {items: [WorkflowTemplate]}
// POST /api/v1/workflow-templates/{id}/use {}    -> UsedTemplate: new drafts (agents, workflow, eval suite)
import { apiErrorFromResponse, apiHeaders, BASE_URL } from "./api";

export interface TemplateSecret {
  name: string;
  purpose: string;
}

export interface WorkflowTemplate {
  id: string;
  wave: number;
  title: string;
  summary: string;
  shows: string[];
  secrets: TemplateSecret[];
  tools: string[];
  /** False when this platform lacks something; `missing` holds `tool:<id>` and `model`. */
  available: boolean;
  missing: string[];
}

export interface UsedTemplate {
  template_id: string;
  workflow_id: string;
  slug: string;
  name: string;
  agents: { template_id: string; id: string; agent_id: string; name: string }[];
  eval_suite_id: string;
  secrets: TemplateSecret[];
  setup: string[];
}

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${BASE_URL}${path}`, { ...init, headers: { "Content-Type": "application/json", ...apiHeaders() } });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as T;
}

export async function listWorkflowTemplates(signal?: AbortSignal): Promise<WorkflowTemplate[]> {
  return (await call<{ items: WorkflowTemplate[] }>("/api/v1/workflow-templates", { signal })).items;
}

export async function applyWorkflowTemplate(id: string): Promise<UsedTemplate> {
  return call<UsedTemplate>(`/api/v1/workflow-templates/${encodeURIComponent(id)}/use`, { method: "POST", body: "{}" });
}

/** "tool:http.request" -> "the tool http.request is off". */
export function missingText(missing: readonly string[]): string {
  return missing.map((item) => (item.startsWith("tool:") ? `the tool ${item.slice(5)} is off` : "no model is available")).join("; ");
}
