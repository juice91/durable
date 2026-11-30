import { describe, expect, it } from "vitest";
import { compilePreview, newStep, placeholdersFor, rowsFromSteps, stepsFromRows, type WfStep } from "./architect-workflow";

const steps: WfStep[] = [
  { kind: "workflow", id: "collect", workflow: "news-fetch", params: { q: "{{input}}" }, version: 2, on_error: "continue", next: "write" },
  { kind: "agent", id: "write", agent: "writer", prompt: "{{previous}}" },
];

describe("the Architect form's sub-workflow step", () => {
  it("round-trips through the form rows, keeping what the form does not edit", () => {
    const { steps: back, errors } = stepsFromRows(rowsFromSteps(steps));
    expect(errors).toEqual({});
    expect(back).toEqual(steps);
  });

  it("reports params that are not a JSON object", () => {
    const rows = rowsFromSteps(steps);
    if (rows[0].kind !== "workflow") throw new Error("expected a workflow row");
    rows[0] = { ...rows[0], paramsText: "[1]" };
    expect(Object.values(stepsFromRows(rows).errors)).toEqual(["Parameters must be a JSON object."]);
  });

  it("compiles into the preview graph and offers its output to later steps", () => {
    const { spec } = compilePreview({ name: "x", description: "", steps });
    expect(spec.steps[0]).toMatchObject({ id: "collect", type: "workflow", workflow_id: "news-fetch", version: 2, next: "write" });
    expect(placeholdersFor(steps, 1)).toContain("{{steps.collect}}");
    expect(newStep("workflow", steps)).toMatchObject({ kind: "workflow", workflow: "", params: {} });
  });
});
