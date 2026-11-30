import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { StepIoPanel } from "./StepIoPanel";
import { StatusPill } from "@/components/runs/StatusPill";
import { WorkflowForm } from "@/components/architect/WorkflowForm";
import { TooltipProvider } from "@/components/ui/Tooltip";
import { deriveRunView } from "@/lib/workflowRunState";
import type { WorkflowSpec } from "@/lib/workflows";

const WAKE = "2026-11-30T09:00:00+00:00";
const spec: WorkflowSpec = {
  spec_version: 1, name: "Nap", input_schema: { type: "object" }, start: "nap",
  steps: [{ id: "nap", type: "sleep", duration: "P3D" }],
};

afterEach(cleanup);

describe("a sleep step on the run page", () => {
  it("shows what it waits for and when it wakes", () => {
    const view = deriveRunView(spec, [
      { seq: 0, type: "step_started", data: { step_id: "nap", step_type: "sleep", input: { duration: "P3D" } }, ts: WAKE },
      { seq: 1, type: "step_sleeping", data: { step_id: "nap", wake_at: WAKE }, ts: WAKE },
    ], "running");
    render(<StepIoPanel step={spec.steps[0]} detail={view.steps.nap} onClose={() => {}} />);
    expect(screen.getByTestId("step-io-state").textContent).toBe("Sleeping");
    expect(screen.getByTestId("step-sleep").textContent).toContain("Sleep for P3D");
    expect(screen.getByTestId("step-sleep").textContent).toContain("Wakes at");
    expect(screen.getByTestId("step-sleep-wake-at").getAttribute("dateTime")).toBe(WAKE);
  });

  it("labels the run sleeping", () => {
    render(<StatusPill status="sleeping" />);
    expect(screen.getByTestId("status-pill").textContent).toBe("Sleeping");
  });
});

describe("the Architect form", () => {
  it("adds a sleep step with a duration or a time", () => {
    render(<TooltipProvider><WorkflowForm options={{ tools: [], agents: [] }} agents={[]} /></TooltipProvider>);
    fireEvent.click(screen.getByRole("button", { name: "Add sleep step" }));
    expect((screen.getByLabelText("Duration") as HTMLInputElement).value).toBe("PT1H");
    expect((screen.getByLabelText("Step id") as HTMLInputElement).value).toBe("wait_1");
  });
});
