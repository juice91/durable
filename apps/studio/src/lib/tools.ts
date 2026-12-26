import { apiErrorFromResponse, apiHeaders, BASE_URL } from "./api";

export type JsonSchema = {
  type?: "object" | "string" | "number" | "integer" | "boolean" | "array";
  title?: string;
  description?: string;
  enum?: Array<string | number>;
  properties?: Record<string, JsonSchema>;
  required?: string[];
  items?: JsonSchema;
  default?: unknown;
  /** Numeric bounds (inclusive), when the schema states them. */
  minimum?: number;
  maximum?: number;
};

export interface ToolDefinition {
  id: string;
  title: string;
  description: string;
  /** One line for people (at most 120 characters); absent from an older API. */
  summary?: string;
  /** The outside service the tool is for ("Integrations"); null or absent: a general tool. */
  integration?: string | null;
  side_effect: boolean;
  external_idempotent: boolean;
  input_schema: JsonSchema;
  allowed: boolean;
  /** True: only a workflow tool step can call it (no agent, no test run); absent otherwise. */
  workflow_step_only?: boolean;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function parseTool(value: unknown): ToolDefinition {
  if (!isRecord(value)
    || typeof value.id !== "string"
    || typeof value.title !== "string"
    || typeof value.description !== "string"
    || typeof value.side_effect !== "boolean"
    || typeof value.external_idempotent !== "boolean"
    || !isRecord(value.input_schema)
    || typeof value.allowed !== "boolean") {
    throw new Error("Invalid tool catalog response");
  }
  return value as unknown as ToolDefinition;
}

async function request(path: string): Promise<unknown> {
  const response = await fetch(`${BASE_URL}${path}`, {
    headers: { "Content-Type": "application/json", ...apiHeaders() },
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response.json();
}

export async function listTools(): Promise<ToolDefinition[]> {
  const data = await request("/api/v1/tools");
  if (!Array.isArray(data)) throw new Error("Invalid tool catalog response");
  return data.map(parseTool);
}

export async function getTool(id: string): Promise<ToolDefinition> {
  return parseTool(await request(`/api/v1/tools/${encodeURIComponent(id)}`));
}
