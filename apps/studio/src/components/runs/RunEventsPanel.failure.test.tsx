import { afterEach, describe, expect, it, vi } from "vitest";
import React from "react";
import "@testing-library/jest-dom";
import { cleanup, render, screen } from "@testing-library/react";
import { getRun, listEvents, type Run } from "@/lib/runs";
import { RunEventsPanel } from "./RunEventsPanel";

vi.mock("@/lib/runs", async (importOriginal) => ({
  ...(await importOriginal<object>()), getRun: vi.fn(), listEvents: vi.fn(), subscribeRun: vi.fn(() => () => undefined),
}));

const failed: Run = {
  run_id: "r-1", agent_id: null, version: null, status: "failed", display_status: "failed", input: "", output: null,
  error: "ModelHTTPError: the model provider returned HTTP 500", heartbeat_at: null, created_at: "2026-11-30T09:00:00Z",
  updated_at: "2026-11-30T09:00:05Z", trace_id: null, conversation_id: null, turn: null,
};
const failure = (classification: string) => ({
  step_id: "pick", step_type: "agent", tool_id: null, error_code: "model_http_error", classification, error: failed.error,
});

afterEach(cleanup);

describe("RunEventsPanel failure class", () => {
  it("says whose problem a failed run is and which step failed", async () => {
    vi.mocked(getRun).mockResolvedValue({ ...failed, failure: failure("model_provider") } as Run);
    vi.mocked(listEvents).mockResolvedValue([]);
    render(<RunEventsPanel runId="r-1" />);
    expect(await screen.findByTestId("run-failure-class")).toHaveTextContent("Model provider problem · step pick");
  });

  it("shows only the error when the platform cannot tell", async () => {
    vi.mocked(getRun).mockResolvedValue({ ...failed, failure: failure("unknown") } as Run);
    vi.mocked(listEvents).mockResolvedValue([]);
    render(<RunEventsPanel runId="r-1" />);
    expect(await screen.findByRole("alert")).toHaveTextContent("HTTP 500");
    expect(screen.queryByTestId("run-failure-class")).toBeNull();
  });
});
