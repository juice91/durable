import React from "react";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { RunEvent, SubscribeHandlers } from "@/lib/runs";
import { routes } from "@/lib/routes";
import { approvalLinks, type Approval } from "@/lib/approvals";
import { stepSummary } from "@/lib/workflowStepSummary";
import type { WorkflowStep } from "@/lib/workflows";

const runsMock = vi.hoisted(() => ({ getRun: vi.fn(), listEvents: vi.fn(), subscribeRun: vi.fn() }));
const wfMock = vi.hoisted(() => ({ getWorkflowVersion: vi.fn() }));

vi.mock("next/link", () => ({ default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => <a href={href} {...rest}>{children}</a> }));
vi.mock("@/lib/runs", async (importOriginal) => ({ ...(await importOriginal<object>()), ...runsMock }));
vi.mock("@/lib/workflows", async (importOriginal) => ({ ...(await importOriginal<object>()), ...wfMock }));

import { WorkflowRunView } from "./WorkflowRunView";
import { SubWorkflowRun } from "./SubWorkflowRun";
import { stepTypeLabel } from "./WorkflowGraph";

const CHILD_ID = "11111111-2222-3333-4444-555555555555";
const spec = {
  spec_version: 1, name: "Parent", input_schema: { type: "object" }, start: "collect",
  steps: [{ id: "collect", type: "workflow", workflow_id: "wf-child", version: null, input: {}, next: null }],
};
const run = (over: Record<string, unknown> = {}) => ({
  run_id: "run-1", kind: "workflow", workflow_id: "wf-1", workflow_version: 1, agent_id: null, version: null,
  status: "running", display_status: "running", input: "{}", output: null, error: null, heartbeat_at: null,
  created_at: "2026-11-13T10:00:00Z", updated_at: "2026-11-13T10:00:05Z", trace_id: null, conversation_id: null, turn: null, ...over,
});
const child = (status: string, display = status) => run({ run_id: CHILD_ID, workflow_id: "wf-child", workflow_version: 3, status, display_status: display });

beforeAll(() => {
  class RO { observe() {} unobserve() {} disconnect() {} }
  vi.stubGlobal("ResizeObserver", RO);
  class DM { m22 = 1; constructor() {} }
  vi.stubGlobal("DOMMatrixReadOnly", DM);
});

let handlers: SubscribeHandlers;
beforeEach(() => {
  runsMock.getRun.mockImplementation(async (id: string) => (id === CHILD_ID ? child("running", "waiting_approval") : run()));
  runsMock.listEvents.mockResolvedValue([]);
  runsMock.subscribeRun.mockImplementation((_id: string, h: SubscribeHandlers) => {
    handlers = h;
    return vi.fn();
  });
  wfMock.getWorkflowVersion.mockResolvedValue({ workflow_id: "wf-1", version: 1, spec, spec_hash: "h", created_at: "", created_by: "u" });
});
afterEach(() => cleanup());

describe("sub-workflow step", () => {
  it("is named and summarised in the graph", () => {
    expect(stepTypeLabel("workflow")).toBe("Workflow");
    const step = spec.steps[0] as unknown as WorkflowStep;
    expect(stepSummary(step, { "wf-child": "News fetch" })?.text).toBe("News fetch latest");
    expect(stepSummary({ ...step, version: 2, input: { q: "x" } } as WorkflowStep)?.text).toBe("wf-child v2 · input: q");
  });

  it("shows the child run's status and links to it", async () => {
    runsMock.getRun.mockResolvedValue(child("completed"));
    render(<SubWorkflowRun runId={CHILD_ID} />);
    const card = await screen.findByTestId("sub-workflow-run");
    await waitFor(() => expect(within(card).getByTestId("status-pill")).toHaveAttribute("data-status", "completed"));
    expect(within(card).getByRole("link", { name: /Open sub-workflow run 11111111/ })).toHaveAttribute("href", routes.workflowRun("wf-child", CHILD_ID));
  });

  it("surfaces an approval waiting inside the child in the parent's run view", async () => {
    render(<WorkflowRunView runId="run-1" workflowId="wf-1" />);
    await screen.findByTestId("workflow-step-collect");
    act(() => handlers.onEvent?.({ seq: 0, type: "step_started", ts: "2026-11-13T10:00:00Z", data: { step_id: "collect", step_type: "workflow", workflow_id: "wf-child", child_run_id: CHILD_ID } } as RunEvent));
    const notice = await screen.findByTestId("sub-workflow-waiting");
    expect(notice).toHaveTextContent("collect");
    expect(within(notice).getByRole("link", { name: /Review/ })).toHaveAttribute("href", routes.workflowRun("wf-child", CHILD_ID));
    act(() => handlers.onEvent?.({ seq: 1, type: "step_completed", ts: "2026-11-13T10:00:05Z", data: { step_id: "collect", output: "ok", child_status: "completed" } } as RunEvent));
    await waitFor(() => expect(screen.queryByTestId("sub-workflow-waiting")).toBeNull());
  });

  it("links a sub-workflow step's approval to the run that waits", () => {
    const approval = { run_id: CHILD_ID, root_run_id: "run-1", kind: "step", workflow_id: "wf-child" } as unknown as Approval;
    expect(approvalLinks(approval).workflowRun).toBe(routes.workflowRun("wf-child", CHILD_ID));
  });
});
