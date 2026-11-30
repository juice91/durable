import { afterEach, describe, expect, it, vi } from "vitest";
import React from "react";
import "@testing-library/jest-dom";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { BackgroundChild } from "@/lib/agentChildren";
import { listBackgroundChildren } from "@/lib/agentChildren";
import { cancelRun } from "@/lib/workflows";
import type { RunEvent } from "@/lib/runs";
import { BackgroundChildren, hasBackgroundChildren } from "./BackgroundChildren";
import { expectNoAxeViolations, AXE_TIMEOUT_MS } from "@/test/a11y";

vi.mock("@/lib/agentChildren", async (importOriginal) => ({ ...(await importOriginal<object>()), listBackgroundChildren: vi.fn() }));
vi.mock("@/lib/workflows", async (importOriginal) => ({ ...(await importOriginal<object>()), cancelRun: vi.fn() }));

const child = (over: Partial<BackgroundChild> = {}): BackgroundChild => ({
  child_run_id: "child-1", kind: "agent", agent_id: "a1", workflow_id: null, name: "Research helper",
  task: "Find the charger", created_at: "2026-11-30T09:00:00Z", latest_run_id: "child-1", status: "running",
  active_run_id: "child-1", question: null,
  messages: [{
    id: "m1", kind: "send", direction: "to_child", state: "delivered", reason: null, body: "also the dock",
    sender_run_id: "parent-1", child_run_id: "child-1", delivered_run_id: "child-1", created_at: null, delivered_at: null,
  }],
  ...over,
});

afterEach(() => {
  cleanup();
  vi.mocked(listBackgroundChildren).mockReset();
  vi.mocked(cancelRun).mockReset();
});

const show = async (...items: BackgroundChild[]) => {
  vi.mocked(listBackgroundChildren).mockResolvedValue(items);
  const view = render(<BackgroundChildren runId="parent-1" />);
  await screen.findAllByTestId("background-child");
  return view;
};

describe("BackgroundChildren", () => {
  it("shows each child with its status, task, messages and a link to its latest run", async () => {
    await show(child({ latest_run_id: "turn-2", active_run_id: null, status: "completed" }));
    const row = screen.getByTestId("background-child");
    expect(row).toHaveTextContent("Research helper");
    expect(row).toHaveTextContent("Find the charger");
    expect(within(row).getByTestId("status-pill")).toHaveAttribute("data-status", "completed");
    expect(row).toHaveTextContent("To the child");
    expect(row).toHaveTextContent("also the dock");
    expect(within(row).getByTestId("background-child-link")).toHaveAttribute("href", expect.stringContaining("turn-2"));
    expect(within(row).queryByRole("button", { name: /Stop/ })).not.toBeInTheDocument();
  });

  it("says whom an open question waits for, and links a person's to its approval card", async () => {
    const question = { message_id: "q", body: "Which dock?", run_id: "child-1", deadline: null };
    await show(
      child({ question: { ...question, route: "parent", approval_key: null } }),
      child({ child_run_id: "child-2", name: "Other", question: { ...question, route: "person", approval_key: "call-9" } }),
    );
    const [first, second] = screen.getAllByTestId("background-child-question");
    expect(first).toHaveTextContent("Waiting for the parent to answer");
    expect(first).toHaveTextContent("Which dock?");
    expect(within(first).queryByRole("link")).not.toBeInTheDocument();
    expect(second).toHaveTextContent("Waiting for a person to answer");
    expect(within(second).getByRole("link", { name: "Answer in Approvals" })).toHaveAttribute(
      "href", "/approvals?approval=child-1%3Acall-9",
    );
  });

  it("stops a running child after a confirmation, cancelling its active run, and reloads", async () => {
    await show(child({ latest_run_id: "turn-2", active_run_id: "turn-2" }));
    vi.mocked(cancelRun).mockResolvedValue({} as never);
    await userEvent.click(screen.getByRole("button", { name: "Stop Research helper" }));
    expect(cancelRun).not.toHaveBeenCalled();
    vi.mocked(listBackgroundChildren).mockResolvedValue([child({ status: "failed", active_run_id: null })]);
    await userEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(cancelRun).toHaveBeenCalledWith("turn-2");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Stop Research helper" })).not.toBeInTheDocument());
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("keeps the dialog open with the server's reason when stopping fails", async () => {
    await show(child());
    vi.mocked(cancelRun).mockRejectedValue(new Error("the run has already ended"));
    await userEvent.click(screen.getByRole("button", { name: "Stop Research helper" }));
    await userEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(await screen.findByText("the run has already ended")).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("says so when the children cannot be read, with Retry", async () => {
    vi.mocked(listBackgroundChildren).mockRejectedValueOnce(new Error("boom")).mockResolvedValue([child()]);
    render(<BackgroundChildren runId="parent-1" />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the background runs");
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByTestId("background-child")).toBeInTheDocument();
  });

  it("has no axe violations", async () => {
    const { container } = await show(child({ question: { message_id: "q", body: "?", run_id: "child-1", deadline: null, route: "person", approval_key: "c" } }));
    await expectNoAxeViolations(container);
  }, AXE_TIMEOUT_MS);

  it("is asked for only by a run that started something in the background", () => {
    const event = (type: RunEvent["type"], data: Record<string, unknown>): RunEvent => ({ seq: 1, type, ts: "2026-11-30T09:00:00Z", data: data as RunEvent["data"] });
    expect(hasBackgroundChildren([event("agent_tool_started", { mode: "background" })])).toBe(true);
    expect(hasBackgroundChildren([event("workflow_tool_started", { mode: "background" })])).toBe(true);
    expect(hasBackgroundChildren([event("agent_tool_started", {}), event("workflow_tool_started", { mode: "wait" }), event("run_started", {})])).toBe(false);
  });
});
