import { afterEach, describe, expect, it, vi } from "vitest";
import React from "react";
import "@testing-library/jest-dom";
import { cleanup, render, screen } from "@testing-library/react";
import { getRun, listEvents, type Run, type RunEvent } from "@/lib/runs";
import { listBackgroundChildren } from "@/lib/agentChildren";
import { RunEventsPanel } from "./RunEventsPanel";

vi.mock("@/lib/runs", async (importOriginal) => ({
  ...(await importOriginal<object>()), getRun: vi.fn(), listEvents: vi.fn(), subscribeRun: vi.fn(() => () => undefined),
}));
vi.mock("@/lib/agentChildren", async (importOriginal) => ({ ...(await importOriginal<object>()), listBackgroundChildren: vi.fn() }));

const run: Run = {
  run_id: "parent-1", agent_id: "a", version: 1, status: "completed", display_status: "completed", input: "", output: null,
  error: null, heartbeat_at: null, created_at: "2026-11-30T09:00:00Z", updated_at: "2026-11-30T09:00:05Z", trace_id: null,
  conversation_id: null, turn: null,
};
const started = (mode?: string): RunEvent => ({
  seq: 1, type: "agent_tool_started", ts: "2026-11-30T09:00:00Z",
  data: { tool_call_id: "c", tool_name: "helper", child_run_id: "child-1", mode } as unknown as RunEvent["data"],
});

afterEach(() => {
  cleanup();
  vi.mocked(listBackgroundChildren).mockReset();
});

describe("RunEventsPanel and background children", () => {
  it("shows the background runs of a run that started one", async () => {
    vi.mocked(getRun).mockResolvedValue(run);
    vi.mocked(listEvents).mockResolvedValue([started("background")]);
    vi.mocked(listBackgroundChildren).mockResolvedValue([{
      child_run_id: "child-1", kind: "agent", agent_id: "b", workflow_id: null, name: "Helper", task: null, created_at: null,
      latest_run_id: "child-1", status: "completed", active_run_id: null, messages: [], question: null,
    }]);
    render(<RunEventsPanel runId="parent-1" />);
    expect(await screen.findByTestId("background-child")).toHaveTextContent("Helper");
    expect(listBackgroundChildren).toHaveBeenCalledWith("parent-1", expect.anything());
  });

  it("asks for nothing when the run only waited for its calls", async () => {
    vi.mocked(getRun).mockResolvedValue(run);
    vi.mocked(listEvents).mockResolvedValue([started()]);
    render(<RunEventsPanel runId="parent-1" />);
    expect(await screen.findByTestId("event-agent-tool-started")).toBeInTheDocument();
    expect(listBackgroundChildren).not.toHaveBeenCalled();
  });
});
