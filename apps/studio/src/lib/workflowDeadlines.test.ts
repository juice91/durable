// Deadlines of waiting steps and runs in Studio: the graph's timeout edge, the words for a wait, the run view's
// state from the events, and the Architect form keeping the run deadline.
import { describe, expect, it } from "vitest";
import type { RunEvent } from "./runs";
import type { WorkflowSpec } from "./workflows";
import { deriveRunView } from "./workflowRunState";
import { stepEdges } from "./workflowGraph";
import { deadlineCountdown, timeoutActionText, timeoutOutcomeText, waitSummary } from "./workflowDeadlines";
import { toApiSpec } from "./architect-workflow";
import { stepSubtitle } from "@/components/workflows/WorkflowGraph";

const DEADLINE = "2026-12-04T09:00:00+00:00";
const RUN_DEADLINE = "2027-01-11T09:00:00+00:00";

const spec: WorkflowSpec = {
  spec_version: 1,
  name: "Escalate",
  input_schema: { type: "object" },
  start: "review",
  limits: { max_run_duration: "P45D" },
  steps: [
    { id: "review", type: "approval", prompt: "ok?", timeout: "P7D", remind_before: "P1D", on_timeout: "continue", timeout_next: "escalate", next: "publish" },
    { id: "escalate", type: "tool", tool_id: "clock.now" },
    { id: "publish", type: "tool", tool_id: "clock.now" },
  ],
};

let seq = 0;
function ev(type: RunEvent["type"], data: Record<string, unknown> = {}): RunEvent {
  const s = seq++;
  return { seq: s, type, data, ts: `2026-11-27T10:00:${String(s).padStart(2, "0")}Z` };
}

const waiting = (extra: Record<string, unknown> = {}) => {
  seq = 0;
  return [
    ev("run_started", { deadline: RUN_DEADLINE }),
    ev("step_started", { step_id: "review", step_type: "approval" }),
    ev("step_waiting", { step_id: "review", prompt: "ok?", deadline: DEADLINE, on_timeout: "continue", timeout_next: "escalate", ...extra }),
  ];
};

describe("the words for a wait", () => {
  it("says how long it waits and what happens then", () => {
    expect(waitSummary({ timeout_hours: 4 })).toBe("timeout 4h");
    expect(waitSummary({ timeout: "P7D" })).toBe("timeout P7D");
    expect(waitSummary({ timeout: 90 })).toBe("timeout 90 s");
    expect(waitSummary({ deadline: { $ref: "input.at" } })).toBe("deadline input.at");
    expect(waitSummary({ timeout: "P7D", on_timeout: "approve" })).toBe("timeout P7D · then approves");
    expect(stepSubtitle(spec.steps[0])).toBe("timeout P7D · then escalate");
  });

  it("names each action", () => {
    expect(timeoutActionText(undefined)).toBe("The run fails");
    expect(timeoutActionText("continue", "escalate")).toBe("The run continues at escalate");
    expect(timeoutActionText("approve")).toBe("Approved automatically");
    expect(timeoutActionText("reject")).toBe("Rejected automatically");
    expect(timeoutActionText("default")).toBe("The default data is submitted");
  });

  it("counts down in days for a long wait", () => {
    const now = Date.parse("2026-11-27T09:00:00Z");
    expect(deadlineCountdown("2026-12-04T09:00:00Z", now)).toBe("in 7 d");
    expect(deadlineCountdown("2026-11-29T12:30:00Z", now)).toBe("in 2 d 3 h");
    expect(deadlineCountdown("2026-11-27T11:05:00Z", now)).toBe("in 2 h 5 min");
    expect(deadlineCountdown("2026-11-27T08:00:00Z", now)).toBe("passed");
  });
});

describe("the graph", () => {
  it("draws the timeout edge beside the normal one", () => {
    expect(stepEdges(spec.steps[0]).map((e) => [e.target, e.kind, e.label])).toEqual([
      ["publish", "next", undefined],
      ["escalate", "timeout", "on timeout"],
    ]);
  });
});

describe("a waiting step in the run view", () => {
  it("has its deadline, action, reminder and the run's deadline", () => {
    const events = [...waiting({ deadline_reason: "run" }), ev("step_reminder", { step_id: "review", deadline: DEADLINE })];
    const view = deriveRunView(spec, events, "running");
    expect(view.steps.review).toMatchObject({
      state: "waiting", deadline: DEADLINE, onTimeout: "continue", timeoutNext: "escalate", deadlineReason: "run",
    });
    expect(view.steps.review.remindedAt).toBe(events[3].ts);
    expect(view.deadline).toBe(RUN_DEADLINE);
  });

  it("after a continue at the timeout, takes the timeout path and not the normal one", () => {
    const view = deriveRunView(spec, [
      ...waiting(),
      ev("step_timed_out", { step_id: "review", on_timeout: "continue", timeout_next: "escalate" }),
      ev("step_completed", { step_id: "review", output: { timed_out: true }, timeout_next: "escalate" }),
      ev("step_started", { step_id: "escalate", step_type: "tool" }),
      ev("step_completed", { step_id: "escalate", output: "now" }),
      ev("run_completed", {}),
    ], "completed");
    expect(view.steps.review.decision).toMatchObject({ kind: "timed_out", timeoutAction: "continue" });
    expect(view.steps.publish).toMatchObject({ state: "skipped", skipReason: "branch_not_taken" });
    expect(timeoutOutcomeText(view.steps.review)).toBe("Nobody decided in time: the run continued at escalate.");
  });

  it("after a decision in time, leaves the timeout path", () => {
    const view = deriveRunView(spec, [
      ...waiting(),
      ev("step_approved", { step_id: "review", decided_by: "ann" }),
      ev("step_completed", { step_id: "review", output: { approved: true, decided_by: "ann" } }),
      ev("step_started", { step_id: "publish", step_type: "tool" }),
    ], "running");
    expect(view.steps.escalate.state).toBe("skipped");
    expect(timeoutOutcomeText(view.steps.review)).toBeNull();
  });

  it.each([
    [{ kind: "step_approved", data: { decided_by: "system:timeout", timed_out: true } }, "Nobody decided in time: approved automatically."],
    [{ kind: "step_rejected", data: { decided_by: "system:timeout", timed_out: true } }, "Nobody decided in time: rejected automatically."],
    [{ kind: "step_approved", data: { decided_by: "system:timeout", timed_out: true, resume_data: { a: 1 } } }, "Nobody decided in time: the default data was submitted."],
    [{ kind: "step_timed_out", data: { reason: "run_deadline" } }, "The run reached its deadline while this step waited."],
    [{ kind: "step_timed_out", data: {} }, "Nobody decided in time: the run failed."],
  ])("says what happened at the timeout (%#)", ({ kind, data }, text) => {
    const view = deriveRunView(spec, [...waiting(), ev(kind as RunEvent["type"], { step_id: "review", ...data })], "running");
    expect(timeoutOutcomeText(view.steps.review)).toBe(text);
  });
});

describe("a sub-workflow step with a deadline", () => {
  const parent: WorkflowSpec = {
    spec_version: 1, name: "Parent", input_schema: { type: "object" }, start: "sub",
    steps: [
      { id: "sub", type: "workflow", workflow_id: "w", timeout: "P1D", on_timeout: "continue", timeout_next: "late", next: "normal" },
      { id: "late", type: "tool", tool_id: "clock.now" },
      { id: "normal", type: "tool", tool_id: "clock.now" },
    ],
  };

  it("draws both paths and takes the one the events name", () => {
    expect(stepEdges(parent.steps[0]).map((e) => [e.target, e.kind])).toEqual([["normal", "next"], ["late", "timeout"]]);
    seq = 0;
    const view = deriveRunView(parent, [
      ev("step_started", { step_id: "sub", step_type: "workflow" }),
      ev("step_deadline", { step_id: "sub", deadline: DEADLINE, on_timeout: "continue", timeout_next: "late" }),
      ev("step_completed", { step_id: "sub", output: { timed_out: true }, timeout_next: "late" }),
      ev("step_started", { step_id: "late", step_type: "tool" }),
    ], "running");
    expect(view.steps.sub).toMatchObject({ deadline: DEADLINE, onTimeout: "continue", timedOutTo: "late" });
    expect(view.steps.normal.state).toBe("skipped");
  });

  it("does not mistake a child's own output for a timeout", () => {
    seq = 0;
    const view = deriveRunView(parent, [
      ev("step_started", { step_id: "sub", step_type: "workflow" }),
      ev("step_completed", { step_id: "sub", output: { timed_out: true } }),
      ev("step_started", { step_id: "normal", step_type: "tool" }),
    ], "running");
    expect(view.steps.late.state).toBe("skipped");
  });
});

describe("the Architect form", () => {
  it("keeps the run deadline a draft set", () => {
    const saved = toApiSpec({ name: "W", description: "", input_description: "x", max_run_duration: "P60D", steps: [] });
    expect(saved).toMatchObject({ max_run_duration: "P60D" });
  });
});
