// The `sleep` step in Studio: the run view's state and wake-up time, the graph node's subtitle and the
// Architect form's restricted format.
import { describe, expect, it } from "vitest";
import type { RunEvent } from "./runs";
import type { WorkflowSpec, WorkflowStep } from "./workflows";
import { deriveRunView } from "./workflowRunState";
import { compilePreview, newStep, placeholdersFor, rowsFromSteps, stepsFromRows, toApiSpec, type WfSpec, type WfStep } from "./architect-workflow";
import { sleepSummary } from "./workflowSleep";
import { stepSubtitle } from "@/components/workflows/WorkflowGraph";

const WAKE = "2026-11-30T09:00:00+00:00";
const LATER = "2026-12-02T09:00:00+00:00";

const spec: WorkflowSpec = {
  spec_version: 1,
  name: "Nap",
  input_schema: { type: "object" },
  start: "nap",
  steps: [
    { id: "nap", type: "sleep", duration: "P3D", next: "each" },
    {
      id: "each", type: "foreach", items: { $ref: "input.times" }, max_items: 3, next: null,
      body: { start: "hold", steps: [{ id: "hold", type: "sleep", until: { $ref: "loop.each.item" } }] },
    },
  ],
};

let seq = 0;
function ev(type: RunEvent["type"], data: Record<string, unknown> = {}): RunEvent {
  const s = seq++;
  return { seq: s, type, data, ts: `2026-11-27T10:00:${String(s).padStart(2, "0")}Z` };
}

const asleep = () => {
  seq = 0;
  return [
    ev("run_started"),
    ev("step_started", { step_id: "nap", step_type: "sleep", input: { duration: "P3D" } }),
    ev("step_sleeping", { step_id: "nap", wake_at: WAKE }),
  ];
};

describe("a sleeping step in the run view", () => {
  it("is sleeping with its wake-up time, and so is the run", () => {
    const view = deriveRunView(spec, asleep(), "running");
    expect(view.steps.nap).toMatchObject({ state: "sleeping", wakeAt: WAKE });
    expect(view.status).toBe("sleeping");
    expect(view.wakeAt).toBe(WAKE);
    expect(view.waiting).toEqual([]);
  });

  it("goes on once the step completes, even while the status frame still says sleeping", () => {
    const done = ev("step_completed", { step_id: "nap", output: { wake_at: WAKE, woke_at: WAKE } });
    const events = asleep();
    const view = deriveRunView(spec, [...events, { ...done, seq: events.length }], "sleeping");
    expect(view.steps.nap.state).toBe("completed");
    expect(view.status).toBe("running");
    expect(view.wakeAt).toBeNull();
  });

  it("is interrupted when the run ends, with no wake-up left", () => {
    const events = asleep();
    const view = deriveRunView(spec, [...events, { seq: events.length, type: "run_failed", data: { status: "failed", error_code: "run_cancelled" }, ts: "2026-11-27T10:01:00Z" }], "sleeping");
    expect(view.steps.nap.state).toBe("failed");
    expect(view.status).toBe("failed");
    expect(view.wakeAt).toBeNull();
  });

  it("takes the earliest wake-up of the loop iterations asleep", () => {
    seq = 0;
    const scope = (index: number) => [{ loop: "each", index }];
    const view = deriveRunView(spec, [
      ev("step_started", { step_id: "each", step_type: "foreach" }),
      ev("step_sleeping", { step_id: "hold", scope: scope(0), wake_at: LATER }),
      ev("step_sleeping", { step_id: "hold", scope: scope(1), wake_at: WAKE }),
    ], "running");
    expect(view.iterations["each.0"].steps.hold.state).toBe("sleeping");
    expect(view.wakeAt).toBe(WAKE);
    expect(view.status).toBe("sleeping");
  });

  it("keeps a recovering run recovering", () => {
    expect(deriveRunView(spec, asleep(), "recovering").status).toBe("recovering");
  });
});

describe("a sleep step in the graph", () => {
  const sleep = (fields: object) => ({ id: "s", type: "sleep", ...fields }) as WorkflowStep;

  it("says how long or until when", () => {
    expect(sleepSummary(sleep({ duration: "P3D" }) as never)).toBe("for P3D");
    expect(sleepSummary(sleep({ duration: 90 }) as never)).toBe("for 90 s");
    expect(sleepSummary(sleep({ until: LATER }) as never)).toBe(`until ${LATER}`);
    expect(sleepSummary(sleep({ until: { $ref: "input.at" } }) as never)).toBe("until input.at");
    expect(sleepSummary(sleep({ until: { $template: "{{ input.day }}T09:00:00Z" } }) as never)).toBe("until {{ input.day }}T09:00:00Z");
    expect(stepSubtitle(sleep({ duration: "PT1H" }))).toBe("for PT1H");
  });
});

describe("the Architect form's sleep step", () => {
  const steps: WfStep[] = [
    { kind: "agent", id: "write", agent: "a", prompt: "{{input}}" },
    { kind: "sleep", id: "wait", duration: "P1D" },
    { kind: "agent", id: "check", agent: "a", prompt: "{{previous}}" },
  ];

  it("round-trips through the rows, keeping exactly one of duration and until", () => {
    expect(stepsFromRows(rowsFromSteps(steps)).steps).toEqual(steps);
    const until: WfStep[] = [{ kind: "sleep", id: "wait", until: LATER }];
    expect(stepsFromRows(rowsFromSteps(until)).steps).toEqual(until);
    expect(newStep("sleep", [])).toEqual({ kind: "sleep", id: "wait_1", duration: "PT1H" });
  });

  it("sends a whole number of seconds typed in the form as a number", () => {
    const [row] = rowsFromSteps([{ kind: "sleep", id: "wait", duration: 60 }]);
    expect(stepsFromRows([row]).steps[0]).toEqual({ kind: "sleep", id: "wait", duration: 60 });
    expect(stepsFromRows([{ ...row, kind: "sleep", mode: "duration", value: " 90 " } as never]).steps[0]).toEqual({ kind: "sleep", id: "wait", duration: 90 });
  });

  it("does not become {{previous}}, but its output can be named", () => {
    expect(placeholdersFor(steps, 2)).toEqual(["{{input}}", "{{previous}}", "{{steps.write}}", "{{steps.wait}}"]);
    expect(placeholdersFor([steps[1]], 1)).toEqual(["{{input}}", "{{steps.wait}}"]);
  });

  it("is drawn in the preview and sent to the API as it is", () => {
    const wf: WfSpec = { name: "n", description: "", input_description: "x", steps };
    expect(compilePreview(wf).spec.steps[1]).toEqual({ id: "wait", type: "sleep", duration: "P1D", next: "check" });
    expect((toApiSpec(wf).steps as unknown[])[1]).toEqual({ kind: "sleep", id: "wait", duration: "P1D" });
  });
});
