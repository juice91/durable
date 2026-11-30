// Run subscriptions: a finished run of a workflow (or of one schedule) starts a turn of an agent in a
// conversation. GET|POST /api/v1/run-subscriptions, DELETE /run-subscriptions/{id}.
// docs/agents/run-subscriptions.md.
import { apiErrorFromResponse, apiHeaders, BASE_URL } from "./api";

export const SUBSCRIPTION_STATUSES = ["completed", "failed", "skipped", "cancelled"] as const;
export type SubscriptionStatus = (typeof SUBSCRIPTION_STATUSES)[number];

export interface RunSubscription {
  id: string;
  conversation_id: string;
  agent_id: string;
  source: { workflow_id: string; schedule_id: string | null };
  workflow_name: string | null;
  on: SubscriptionStatus[];
  enabled: boolean;
  /** Why the platform disabled it ("agent_archived", "forbidden", ...); null otherwise. */
  disabled_reason: string | null;
  created_by: string;
  created_at: string;
  updated_at: string;
}

export interface RunSubscriptionCreate {
  conversation_id: string;
  /** Every run of the workflow, or only the runs one of its schedules started. */
  source: { workflow_id: string } | { schedule_id: string };
  on: SubscriptionStatus[];
}

async function call(path: string, init: RequestInit = {}): Promise<Response> {
  const response = await fetch(`${BASE_URL}${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", ...apiHeaders() },
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response;
}

export async function listRunSubscriptions(workflowId: string, signal?: AbortSignal): Promise<RunSubscription[]> {
  const response = await call(`/api/v1/run-subscriptions?workflow_id=${encodeURIComponent(workflowId)}&limit=200`, { signal });
  return ((await response.json()) as { items: RunSubscription[] }).items;
}

export async function createRunSubscription(body: RunSubscriptionCreate): Promise<RunSubscription> {
  const response = await call("/api/v1/run-subscriptions", { method: "POST", body: JSON.stringify(body) });
  return response.json();
}

export async function deleteRunSubscription(id: string): Promise<void> {
  await call(`/api/v1/run-subscriptions/${encodeURIComponent(id)}`, { method: "DELETE" });
}
