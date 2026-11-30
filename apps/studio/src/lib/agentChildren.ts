// The children a run started in the background (docs/agents/communication.md): `GET /runs/{id}/children`.
import { apiErrorFromResponse, apiHeaders, BASE_URL } from "./api";
import type { RunStatus } from "./runs";

/** One message between a run and its background child (`GET /runs/{id}/messages` items). */
export interface AgentMessage {
  id: string;
  kind: "send" | "question" | "reply" | "notice";
  direction: "to_child" | "to_parent";
  state: "queued" | "delivered" | "undeliverable";
  reason: string | null;
  body: string;
  sender_run_id: string;
  child_run_id: string;
  delivered_run_id: string | null;
  created_at: string | null;
  delivered_at: string | null;
}

/** A question a child waits on: for its parent, then for a person (whose approval card `approval_key` names). */
export interface OpenQuestion {
  message_id: string;
  route: "parent" | "person";
  body: string;
  /** The run that asks (the child, or a turn of its conversation). */
  run_id: string;
  approval_key: string | null;
  deadline: string | null;
}

export interface BackgroundChild {
  child_run_id: string;
  kind: "agent" | "workflow";
  agent_id: string | null;
  workflow_id: string | null;
  /** The agent's or workflow's name (null: it no longer exists). */
  name: string | null;
  task: string | null;
  created_at: string | null;
  /** The newest run of the child (a message can reopen it as a new turn), and that run's status. */
  latest_run_id: string;
  status: RunStatus;
  /** The run to stop, while one has not ended. */
  active_run_id: string | null;
  messages: AgentMessage[];
  question: OpenQuestion | null;
}

export async function listBackgroundChildren(runId: string, { signal }: { signal?: AbortSignal } = {}): Promise<BackgroundChild[]> {
  const response = await fetch(`${BASE_URL}/api/v1/runs/${encodeURIComponent(runId)}/children`, { headers: apiHeaders(), signal });
  if (!response.ok) throw await apiErrorFromResponse(response);
  const body: { items: BackgroundChild[] } = await response.json();
  return body.items;
}
