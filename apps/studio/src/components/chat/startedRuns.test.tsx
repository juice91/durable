// A workflow run the Architect started from the chat (`control__workflow_run_start`): the run's link under the
// call, and the approvals that run waits for, as cards in the same conversation.
import React from "react";
import "@testing-library/jest-dom";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatTab } from "@/components/agentPage/ChatTab";
import { api, type AgentSpec, type AgentVersion } from "@/lib/api";
import { getConversation, listConversations, type ConversationRun } from "@/lib/conversations";
import { getRun, listEvents, subscribeRun, type RunEvent, type RunEventData } from "@/lib/runs";
import { decideToolApproval, listRunApprovals, refreshPendingApprovals, type Approval } from "@/lib/approvals";
import { fetchModels } from "@/lib/metrics";
import { getRequestContext } from "@/lib/requestContext";
import { routes } from "@/lib/routes";
import { startTurnWithOptions } from "@/components/chat/turnApi";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import { startedRuns } from "./toolCalls";

vi.mock("next/navigation", () => ({
  usePathname: () => null,
  useParams: () => ({}),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
}));
vi.mock("@/lib/api", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/lib/api")>();
  return { ...original, api: { agents: { list: vi.fn(), get: vi.fn() }, versions: { list: vi.fn() } } };
});
vi.mock("@/components/chat/turnApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/components/chat/turnApi")>()),
  startTurnWithOptions: vi.fn(),
}));
vi.mock("@/lib/metrics", async (importOriginal) => ({ ...(await importOriginal<typeof import("@/lib/metrics")>()), fetchModels: vi.fn() }));
vi.mock("@/lib/requestContext", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/requestContext")>()),
  getRequestContext: vi.fn(),
  validateRequestContext: vi.fn(),
}));
vi.mock("@/lib/conversations", () => ({ createConversation: vi.fn(), getConversation: vi.fn(), listConversations: vi.fn(), renameConversation: vi.fn() }));
vi.mock("@/lib/runs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/runs")>()),
  getRun: vi.fn(),
  listEvents: vi.fn(),
  subscribeRun: vi.fn(),
}));
vi.mock("@/lib/approvals", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/approvals")>()),
  refreshPendingApprovals: vi.fn(),
  listRunApprovals: vi.fn(),
  decideToolApproval: vi.fn(),
}));

const spec = { spec_version: 1, name: "Architect", instructions: "x", model: { provider: "test", name: "echo" }, tools: [] } as unknown as AgentSpec;
const agent = { id: "agent-1", name: "Architect", draft_spec: spec, latest_version: 1 };
const version: AgentVersion = { agent_id: "agent-1", version: 1, spec, spec_hash: "h", created_at: "2026-11-15T00:00:00Z", created_by: "dev" };
const ev = (seq: number, type: RunEvent["type"], data: unknown): RunEvent => ({ seq, type, data: data as RunEventData, ts: "2026-11-15T00:00:00Z" });

const START = "control__workflow_run_start";
const started = (content: unknown = { run_id: "wf-run-1", workflow_id: "wf-1", version: 2, status: "queued" }, status = "ok"): RunEvent[] => [
  ev(0, "run_started", { input: "run it" }),
  ev(1, "model_message", { model_request: 0, text: "", tool_calls: [{ tool_call_id: "r1", tool_name: START, args: { workflow_id: "wf-1", input: {} } }] }),
  ev(2, "tool_result", { tool_call_id: "r1", tool_name: START, status, content }),
  ev(3, "model_message", { model_request: 1, text: "The run waits for your approval.", is_final: true }),
  ev(4, "run_completed", {}),
];

const turnRun = (): ConversationRun => ({
  run_id: "run-1", agent_id: "agent-1", version: 1, status: "completed", display_status: "completed",
  input: "run it", output: null, error: null, heartbeat_at: null, created_at: "2026-11-15T00:00:00Z", updated_at: "2026-11-15T00:00:00Z",
  trace_id: null, conversation_id: "conv-1", turn: 1,
});

const waiting: Approval = {
  run_id: "wf-run-1", kind: "tool", approval_key: "c9", tool_call_id: "c9", step_id: null, root_run_id: "wf-run-1",
  agent_id: null, workflow_id: "wf-1", tool_name: "http__request", args: { url: "https://example.test" }, prompt: null,
  summary: "Post the digest.", status: "pending", requested_at: "2026-11-15T00:00:00Z", deadline: null,
  decided_at: null, decision: null, decided_by: null, run_status: "running",
};

function openConversation(events: RunEvent[]) {
  vi.mocked(getConversation).mockResolvedValue({
    id: "conv-1", agent_id: "agent-1", title: "Chat", turn_count: 1, created_at: "2026-11-15T00:00:00Z", updated_at: "2026-11-15T00:00:00Z", runs: [turnRun()],
  });
  vi.mocked(listEvents).mockResolvedValue(events);
  window.history.replaceState({}, "", routes.agentChat("agent-1", { conversation: "conv-1" }));
  return render(<ChatTab agentId="agent-1" conversationId="conv-1" />);
}

beforeEach(() => {
  vi.clearAllMocks();
  window.sessionStorage.clear();
  window.localStorage.clear();
  vi.mocked(api.agents.get).mockResolvedValue(agent as never);
  vi.mocked(api.versions.list).mockResolvedValue([version]);
  vi.mocked(fetchModels).mockResolvedValue([]);
  vi.mocked(getRequestContext).mockResolvedValue({ agent_id: "agent-1", version: 1, draft: false, fields: [], schema: { type: "object", properties: {} } });
  vi.mocked(listConversations).mockResolvedValue({ items: [], next_before: null });
  vi.mocked(refreshPendingApprovals).mockResolvedValue(undefined);
  vi.mocked(getRun).mockImplementation(async (id: string) => ({ run_id: id, status: id === "wf-run-1" ? "running" : "completed" }) as never);
  vi.mocked(listRunApprovals).mockResolvedValue([]);
  vi.mocked(decideToolApproval).mockResolvedValue(undefined as never);
  vi.mocked(subscribeRun).mockImplementation(() => () => undefined);
  vi.mocked(startTurnWithOptions).mockImplementation(() => new Promise(() => undefined));
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("startedRuns (the stored events)", () => {
  it("reads the run and workflow of a successful start", () => {
    expect(startedRuns(started())).toEqual([{ toolCallId: "r1", runId: "wf-run-1", workflowId: "wf-1", version: 2 }]);
  });

  it("reads nothing from a denied, refused or unfinished call", () => {
    expect(startedRuns(started("denied", "denied"))).toEqual([]);
    expect(startedRuns(started({ error: { code: "invalid", message: "no" } }))).toEqual([]);
    expect(startedRuns(started().slice(0, 2))).toEqual([]);
  });
});

describe("a run started from the chat", () => {
  it("is linked under its call", async () => {
    openConversation(started());
    const link = await screen.findByRole("link", { name: "Open workflow run" });
    expect(link).toHaveAttribute("href", routes.workflowRun("wf-1", "wf-run-1"));
    expect(screen.getByTestId("tool-call-workflow")).toHaveTextContent("Started a run of version 2");
  });

  it("shows what the run waits for as an approval card, and decides it there", async () => {
    vi.mocked(listRunApprovals).mockResolvedValue([waiting]);
    openConversation(started());
    const region = await screen.findByRole("region", { name: "Waiting in the started run" });
    expect(region).toHaveTextContent("Post the digest.");
    expect(listRunApprovals).toHaveBeenCalledWith("wf-run-1", expect.anything());
    expect(await screen.findByTestId("chat-waiting-banner")).toHaveTextContent("Waiting for your decision on 1 card");
    fireEvent.click(within(region).getByRole("button", { name: /^Approve/ }));
    await waitFor(() => expect(decideToolApproval).toHaveBeenCalled());
    // Decided: nothing waits for the person any more.
    await waitFor(() => expect(screen.queryByTestId("chat-waiting-banner")).toBeNull());
    expect(vi.mocked(decideToolApproval).mock.calls[0].slice(0, 3)).toEqual(["wf-run-1", "c9", "approve"]);
  });

  it("shows no approval area when the run waits for nothing, and asks no more once it has ended", async () => {
    vi.mocked(getRun).mockImplementation(async (id: string) => ({ run_id: id, status: "completed" }) as never);
    openConversation(started());
    await screen.findByRole("link", { name: "Open workflow run" });
    await waitFor(() => expect(listRunApprovals).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("region", { name: "Waiting in the started run" })).toBeNull();
  });

  it("counts the turn's own waiting call, with the card's warning when it would be refused", async () => {
    vi.mocked(getRun).mockResolvedValue({ run_id: "run-1", status: "waiting_approval" } as never);
    vi.mocked(getConversation).mockResolvedValue({
      id: "conv-1", agent_id: "agent-1", title: "Chat", turn_count: 1, created_at: "2026-11-15T00:00:00Z", updated_at: "2026-11-15T00:00:00Z",
      runs: [{ ...turnRun(), status: "waiting_approval", display_status: "waiting_approval" }],
    });
    vi.mocked(listEvents).mockResolvedValue([
      ev(0, "run_started", { input: "publish it" }),
      ev(1, "model_message", { model_request: 0, text: "", tool_calls: [{ tool_call_id: "p1", tool_name: "architect__publish_agent", args: { id: "a1" } }] }),
      ev(2, "tool_approval_waiting", { tool_call_id: "p1", tool_name: "architect__publish_agent", args: { id: "a1" }, deadline: "2099-01-02T10:31:00Z", refusal: { code: "model_setting", message: "the model takes no temperature", fix: "Remove it." } }),
    ]);
    window.history.replaceState({}, "", routes.agentChat("agent-1", { conversation: "conv-1" }));
    render(<ChatTab agentId="agent-1" conversationId="conv-1" />);
    expect(await screen.findByTestId("chat-waiting-banner")).toHaveTextContent("Waiting for your decision on 1 card");
    expect(screen.getByTestId("approval-refusal-tool-p1")).toHaveTextContent("Approving will fail: the model takes no temperature. Remove it.");
    expect(screen.getByTestId("approval-expiry-tool-p1")).toHaveTextContent("it is denied.");
  });

  it("has no axe violations", async () => {
    vi.mocked(listRunApprovals).mockResolvedValue([waiting]);
    const view = openConversation(started());
    await screen.findByRole("region", { name: "Waiting in the started run" });
    await expectNoAxeViolations(view.container);
  }, AXE_TIMEOUT_MS);
});
