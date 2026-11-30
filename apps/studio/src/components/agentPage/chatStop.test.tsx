import React from "react";
import "@testing-library/jest-dom";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatTab } from "@/components/agentPage/ChatTab";
import { api, ApiError, type AgentSpec, type AgentVersion } from "@/lib/api";
import { getConversation, listConversations, type ConversationRun } from "@/lib/conversations";
import { getRun, listEvents, subscribeRun, type RunEvent, type RunEventData, type SubscribeHandlers } from "@/lib/runs";
import { refreshPendingApprovals } from "@/lib/approvals";
import { fetchModels } from "@/lib/metrics";
import { getRequestContext } from "@/lib/requestContext";
import { routes } from "@/lib/routes";
import { cancelRun } from "@/lib/workflows";

// Stop on a chat turn (native runtime; the AG-UI case is in agUiChat.test.tsx).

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
vi.mock("@/lib/conversations", () => ({
  createConversation: vi.fn(),
  getConversation: vi.fn(),
  listConversations: vi.fn(),
  renameConversation: vi.fn(),
}));
vi.mock("@/lib/runs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/runs")>()),
  getRun: vi.fn(),
  listEvents: vi.fn(),
  subscribeRun: vi.fn(),
}));
vi.mock("@/lib/workflows", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/workflows")>()),
  cancelRun: vi.fn(),
}));
vi.mock("@/lib/approvals", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/approvals")>()),
  decideToolApproval: vi.fn(),
  refreshPendingApprovals: vi.fn(),
}));

const spec = { spec_version: 1, name: "Triage", instructions: "Triage", model: { provider: "test", name: "hang" }, tools: [] } as unknown as AgentSpec;
const agent = { id: "agent-1", name: "Triage", draft_spec: spec, latest_version: 1 };
const version: AgentVersion = { agent_id: "agent-1", version: 1, spec, spec_hash: "h", created_at: "2026-11-15T00:00:00Z", created_by: "dev" };
const ev = (seq: number, type: RunEvent["type"], data: unknown): RunEvent => ({ seq, type, data: data as RunEventData, ts: "2026-11-15T00:00:00Z" });

const turnRun = (runId: string, display: ConversationRun["display_status"]): ConversationRun => ({
  run_id: runId,
  agent_id: "agent-1",
  version: 1,
  status: display === "waiting_approval" ? "running" : display,
  display_status: display,
  input: "hi",
  output: null,
  error: null,
  heartbeat_at: null,
  created_at: "2026-11-15T00:00:00Z",
  updated_at: "2026-11-15T00:00:00Z",
  trace_id: null,
  conversation_id: "conv-1",
  turn: 1,
});

let handlers: SubscribeHandlers | null = null;

function openConversation(display: ConversationRun["display_status"], events: RunEvent[]) {
  vi.mocked(getConversation).mockResolvedValue({
    id: "conv-1",
    agent_id: "agent-1",
    title: "Chat",
    turn_count: 1,
    created_at: "2026-11-15T00:00:00Z",
    updated_at: "2026-11-15T00:00:00Z",
    runs: [turnRun("run-1", display)],
  });
  vi.mocked(listEvents).mockResolvedValue(events);
  window.history.replaceState({}, "", routes.agentChat("agent-1", { conversation: "conv-1" }));
  return render(<ChatTab agentId="agent-1" conversationId="conv-1" />);
}

beforeEach(() => {
  vi.clearAllMocks();
  handlers = null;
  window.sessionStorage.clear();
  window.localStorage.clear();
  vi.mocked(api.agents.get).mockResolvedValue(agent as never);
  vi.mocked(api.versions.list).mockResolvedValue([version]);
  vi.mocked(fetchModels).mockResolvedValue([]);
  vi.mocked(getRequestContext).mockResolvedValue({ agent_id: "agent-1", version: 1, draft: false, fields: [], schema: { type: "object", properties: {} } });
  vi.mocked(listConversations).mockResolvedValue({ items: [], next_before: null });
  vi.mocked(refreshPendingApprovals).mockResolvedValue(undefined);
  vi.mocked(getRun).mockResolvedValue({ run_id: "run-1" } as never);
  vi.mocked(subscribeRun).mockImplementation((_id, next) => {
    handlers = next;
    return () => undefined;
  });
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
});
afterEach(() => vi.unstubAllGlobals());


const started = [ev(0, "run_started", { input: "hi" })];
const stopped = (status: "failed" | "needs_attention") => [
  ev(1, "cancel_requested", { requested_by: "dev" }),
  ev(2, "run_failed", { status, error: "run cancelled", error_code: "run_cancelled" }),
];
const answer = { run_id: "run-1", kind: "agent", status: "failed", display_status: "failed", error_code: "run_cancelled", cancelled: true, requested_by: "dev", approvals_closed: 0 } as const;

describe("stopping a chat turn", () => {
  it("stops a running turn and unlocks the composer", async () => {
    openConversation("running", started);
    vi.mocked(cancelRun).mockImplementation(async () => {
      vi.mocked(listEvents).mockResolvedValue([...started, ...stopped("failed")]);
      return answer;
    });
    const stop = await screen.findByRole("button", { name: "Stop" });
    fireEvent.click(stop);
    await waitFor(() => expect(cancelRun).toHaveBeenCalledWith("run-1"));
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Message" })).toBeEnabled());
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
    expect(await screen.findByTestId("turn-capability-error")).toHaveTextContent("The turn was stopped.");
  });

  it("offers no Stop for a finished turn", async () => {
    openConversation("completed", [...started, ev(1, "run_completed", { output: "done" })]);
    await screen.findByRole("button", { name: "Send message" });
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
  });

  it("says a tool may have acted when the stopped turn needs attention", async () => {
    openConversation("needs_attention", [...started, ...stopped("needs_attention")]);
    expect(await screen.findByTestId("turn-capability-error")).toHaveTextContent("a tool was still running");
  });

  it("keeps the Stop button and says why when the cancel is not finished", async () => {
    openConversation("running", started);
    vi.mocked(cancelRun).mockRejectedValue(new ApiError(503, "cancel recorded but not finished"));
    fireEvent.click(await screen.findByRole("button", { name: "Stop" }));
    expect(await screen.findByText(/finishes automatically/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Stop" })).toBeEnabled());
    act(() => {
      handlers?.onEvent?.(stopped("failed")[1]);
    });
    await waitFor(() => expect(screen.queryByRole("button", { name: "Stop" })).toBeNull());
  });
});
