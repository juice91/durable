// The Architect's suggested replies (`ui.suggest_replies`) in the Chat tab: buttons under the latest completed
// turn, rendered from the run's stored events, plain text only; a click sends that text as the person's message.
import React from "react";
import "@testing-library/jest-dom";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatTab } from "@/components/agentPage/ChatTab";
import { api, type AgentSpec, type AgentVersion } from "@/lib/api";
import { getConversation, listConversations, type ConversationRun } from "@/lib/conversations";
import { getRun, listEvents, subscribeRun, type RunEvent, type RunEventData } from "@/lib/runs";
import { refreshPendingApprovals } from "@/lib/approvals";
import { fetchModels } from "@/lib/metrics";
import { getRequestContext } from "@/lib/requestContext";
import { routes } from "@/lib/routes";
import { startTurnWithOptions } from "@/components/chat/turnApi";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import { suggestedReplies } from "./quickReplies";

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
}));

const spec = { spec_version: 1, name: "Architect", instructions: "x", model: { provider: "test", name: "echo" }, tools: ["ui.suggest_replies"] } as unknown as AgentSpec;
const agent = { id: "agent-1", name: "Architect", draft_spec: spec, latest_version: 1 };
const version: AgentVersion = { agent_id: "agent-1", version: 1, spec, spec_hash: "h", created_at: "2026-11-15T00:00:00Z", created_by: "dev" };
const ev = (seq: number, type: RunEvent["type"], data: unknown): RunEvent => ({ seq, type, data: data as RunEventData, ts: "2026-11-15T00:00:00Z" });

const REPLIES = ["發布", "先加一個審核步驟"];
const suggestion = (replies: unknown, status = "ok"): RunEvent[] => [
  ev(0, "run_started", { input: "make it" }),
  ev(1, "model_message", { model_request: 0, text: "", tool_calls: [{ tool_call_id: "s1", tool_name: "ui__suggest_replies", args: { replies } }] }),
  ev(2, "tool_result", { tool_call_id: "s1", tool_name: "ui__suggest_replies", status, result: { shown: 2 } }),
  ev(3, "model_message", { model_request: 1, text: "已存成草稿。要怎麼做？", is_final: true }),
  ev(4, "run_completed", {}),
];

const turnRun = (display: ConversationRun["display_status"]): ConversationRun => ({
  run_id: "run-1", agent_id: "agent-1", version: 1, status: display === "waiting_approval" ? "running" : display, display_status: display,
  input: "make it", output: null, error: null, heartbeat_at: null, created_at: "2026-11-15T00:00:00Z", updated_at: "2026-11-15T00:00:00Z",
  trace_id: null, conversation_id: "conv-1", turn: 1,
});

function openConversation(display: ConversationRun["display_status"], events: RunEvent[]) {
  vi.mocked(getConversation).mockResolvedValue({
    id: "conv-1", agent_id: "agent-1", title: "Chat", turn_count: 1, created_at: "2026-11-15T00:00:00Z", updated_at: "2026-11-15T00:00:00Z", runs: [turnRun(display)],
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
  vi.mocked(getRun).mockResolvedValue({ run_id: "run-1" } as never);
  vi.mocked(subscribeRun).mockImplementation(() => () => undefined);
  vi.mocked(startTurnWithOptions).mockImplementation(() => new Promise(() => undefined));
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("suggestedReplies (the stored events)", () => {
  it("reads the last successful call, trimmed, without repeats", () => {
    expect(suggestedReplies(suggestion([" 發布 ", "發布", "取消"]))).toEqual(["發布", "取消"]);
    const twice = [...suggestion(["old"]).slice(0, 3), ev(3, "tool_call", { tool_call_id: "s2", tool_name: "ui__suggest_replies", args: JSON.stringify({ replies: ["new"] }) }), ev(4, "tool_result", { tool_call_id: "s2", tool_name: "ui__suggest_replies", status: "ok" })];
    expect(suggestedReplies(twice)).toEqual(["new"]);
  });

  it("offers nothing for a call that failed, has no result, or whose arguments are not short strings", () => {
    expect(suggestedReplies(suggestion(REPLIES, "error"))).toEqual([]);
    expect(suggestedReplies(suggestion(REPLIES).slice(0, 2))).toEqual([]);
    expect(suggestedReplies(suggestion("發布"))).toEqual([]);
    expect(suggestedReplies(suggestion([{ html: "<b>" }, 3, "", "x".repeat(121)]))).toEqual([]);
    expect(suggestedReplies(suggestion(["1", "2", "3", "4", "5", "6", "7"]))).toHaveLength(6);
  });
});

describe("quick replies in the chat", () => {
  it("shows the stored replies as buttons after a reload, hides the tool call, and sends the clicked one once", async () => {
    openConversation("completed", suggestion(REPLIES));
    const group = await screen.findByRole("group", { name: "Suggested replies" });
    expect(within(group).getAllByRole("button").map((button) => button.textContent)).toEqual(REPLIES);
    expect(screen.queryByTestId("tool-call-card")).toBeNull();
    expect(screen.getByTestId("chat-transcript").textContent).not.toContain("shown");
    const button = within(group).getByRole("button", { name: "發布" });
    expect(button).toHaveAttribute("type", "button"); // a native button: Tab, Enter and Space reach it
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await waitFor(() => expect(startTurnWithOptions).toHaveBeenCalledTimes(1));
    expect(JSON.stringify(vi.mocked(startTurnWithOptions).mock.calls[0])).toContain("發布");
    expect(screen.queryByRole("group", { name: "Suggested replies" })).toBeNull();
  });

  it("renders a reply as plain text, never as markup", async () => {
    openConversation("completed", suggestion(['<img src=x onerror="alert(1)">', "[link](https://evil.example)"]));
    const group = await screen.findByRole("group", { name: "Suggested replies" });
    expect(group.querySelector("img, a")).toBeNull();
    expect(group).toHaveTextContent('<img src=x onerror="alert(1)">');
  });

  it("goes away once the person types their own message", async () => {
    openConversation("completed", suggestion(REPLIES));
    await screen.findByRole("group", { name: "Suggested replies" });
    const box = screen.getByRole("textbox", { name: "Message" });
    await waitFor(() => expect(box).toBeEnabled());
    fireEvent.change(box, { target: { value: "something else" } });
    fireEvent.keyDown(box, { key: "Enter", code: "Enter" });
    await waitFor(() => expect(screen.queryByRole("group", { name: "Suggested replies" })).toBeNull());
  });

  it("offers nothing while the turn still runs, and keeps a failed call's card", async () => {
    openConversation("running", suggestion(REPLIES).slice(0, 3));
    await screen.findByTestId("chat-transcript");
    expect(screen.queryByRole("group", { name: "Suggested replies" })).toBeNull();
    cleanup();
    openConversation("completed", suggestion(REPLIES, "error"));
    expect(await screen.findByTestId("tool-call-card")).toHaveTextContent("ui__suggest_replies");
    expect(screen.queryByRole("group", { name: "Suggested replies" })).toBeNull();
  });

  it("has no axe violations", async () => {
    const view = openConversation("completed", suggestion(REPLIES));
    await screen.findByRole("group", { name: "Suggested replies" });
    await expectNoAxeViolations(view.container);
  }, AXE_TIMEOUT_MS);
});
