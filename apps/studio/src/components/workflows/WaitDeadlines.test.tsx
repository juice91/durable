import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { StepIoPanel } from "./StepIoPanel";
import { ApprovalCard } from "@/components/approvals/ApprovalCard";
import { TooltipProvider } from "@/components/ui/Tooltip";
import { deriveRunView } from "@/lib/workflowRunState";
import type { WorkflowSpec } from "@/lib/workflows";

const DEADLINE = "2099-12-04T09:00:00+00:00";
const spec: WorkflowSpec = {
  spec_version: 1, name: "Ask", input_schema: { type: "object" }, start: "ask",
  steps: [{ id: "ask", type: "input", prompt: "Which?", timeout: "P7D", on_timeout: "default", default_data: { a: 1 }, resume_schema: { type: "object" } }],
};
const started = [
  { seq: 0, type: "step_started" as const, data: { step_id: "ask", step_type: "input" }, ts: DEADLINE },
  { seq: 1, type: "step_waiting" as const, data: { step_id: "ask", prompt: "Which?", deadline: DEADLINE, on_timeout: "default" }, ts: DEADLINE },
];

afterEach(cleanup);

describe("a waiting step on the run page", () => {
  it("shows the deadline, the time left and what happens then, for an input step too", () => {
    const view = deriveRunView(spec, [...started, { seq: 2, type: "step_reminder", data: { step_id: "ask" }, ts: DEADLINE }], "running");
    render(<StepIoPanel step={spec.steps[0]} detail={view.steps.ask} onClose={() => {}} />);
    const panel = screen.getByTestId("step-wait");
    expect(panel.textContent).toContain("Deadline");
    expect(panel.textContent).toMatch(/in \d+ d/);
    expect(panel.textContent).toContain("At the deadline: The default data is submitted");
    expect(panel.textContent).toContain("Reminder");
  });

  it("shows what happened at the timeout", () => {
    const view = deriveRunView(spec, [
      ...started,
      { seq: 2, type: "step_approved", data: { step_id: "ask", decided_by: "system:timeout", timed_out: true, resume_data: { a: 1 } }, ts: DEADLINE },
    ], "running");
    render(<StepIoPanel step={spec.steps[0]} detail={view.steps.ask} onClose={() => {}} />);
    expect(screen.getByTestId("step-timeout-outcome").textContent).toBe("Nobody decided in time: the default data was submitted.");
  });
});

describe("the approval card", () => {
  it("says what happens at the deadline, that it reminded and that the run's deadline counts", () => {
    render(
      <TooltipProvider>
        <ApprovalCard
          approval={{ kind: "step", runId: "r", stepId: "gate", prompt: "ok?", deadline: DEADLINE, onTimeout: "continue", timeoutNext: "late", deadlineReason: "run", remindedAt: DEADLINE }}
          onRefresh={() => {}}
        />
      </TooltipProvider>,
    );
    expect(screen.getByTestId("approval-on-timeout-gate").textContent).toContain("The run fails: its own deadline comes first");
    expect(screen.getByTestId("approval-reminded-gate").textContent).toContain("Reminder");
  });

  it("names the step it continues at", () => {
    render(
      <TooltipProvider>
        <ApprovalCard approval={{ kind: "step", runId: "r", stepId: "gate", prompt: "ok?", deadline: DEADLINE, onTimeout: "continue", timeoutNext: "late" }} onRefresh={() => {}} />
      </TooltipProvider>,
    );
    expect(screen.getByTestId("approval-on-timeout-gate").textContent).toContain("The run continues at late");
    expect(screen.queryByTestId("approval-reminded-gate")).toBeNull();
  });
});
