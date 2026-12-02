/** The workflow form and the new step kinds of the restricted format: foreach, loop, approval, input and todo. */
import React from "react";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/Tooltip";
import { WorkflowForm } from "./WorkflowForm";
import {
  ArchitectApiError,
  compilePreview,
  placeholdersFor,
  problemsFor,
  rowsFromSteps,
  stepsFromRows,
  type WfSpec,
} from "@/lib/architect-workflow";

const options = {
  tools: [{ id: "clock.now", title: "Clock", description: "The time", requires_approval: false }],
  agents: [{ id: "writer", name: "Writer" }],
};
const agents = [{ id: "writer", name: "Writer", versions: 1, archived: false }];

const spec: WfSpec = {
  name: "Every kind",
  id: "every-kind",
  description: "",
  input_description: "A list.",
  steps: [
    { kind: "agent", id: "draft", agent: "writer", input: { prompt: { $ref: "input.input" } } },
    {
      kind: "foreach", id: "each", items: "{{steps.draft}}", max_items: 5, concurrency: 2,
      body: { steps: [{ kind: "agent", id: "one", agent: "ghost", input: { item: { $ref: "loop.each.item" } } }] },
    },
    {
      kind: "loop", id: "again", max_iterations: 3, until: { op: "eq", left: 1, right: 1 },
      body: { steps: [{ kind: "tool", id: "tick", tool: "clock.now", params: {} }] },
    },
    { kind: "approval", id: "ok", prompt: "Send it?", timeout: "PT1H", on_timeout: "reject" },
    { kind: "input", id: "ask", prompt: "Which?", timeout: 600, resume_schema: { type: "object" } },
    {
      kind: "parallel", id: "both",
      branches: [
        { kind: "tool", id: "stamp", tool: "clock.now", params: { zone: "UTC" } },
        { kind: "agent", id: "thank", agent: "writer", prompt: "thanks" },
      ],
    },
    { kind: "todo", id: "open_item", source_node_type: "n8n-nodes-base.code", reason: "code_node" },
    {
      kind: "branch", id: "end_gate", default: "ret_done",
      cases: [{ when: { op: "eq", left: 1, right: 2 }, next: "ret_done" }],
    },
    { kind: "tool", id: "ret_done", tool: "clock.now", params: {} },
  ],
};

let posted: Record<string, unknown> | null;
beforeEach(() => {
  process.env.NEXT_PUBLIC_EAP_DEV_TOKEN = "Bearer test";
  vi.stubGlobal("DOMMatrixReadOnly", class { m22 = 1; });
  posted = null;
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    posted = init?.body ? JSON.parse(String(init.body)) : null;
    return new Response(JSON.stringify({ id: "every-kind", workflow_id: "wf-1", version: null, published: false, warnings: [] }),
      { status: 200, headers: { "Content-Type": "application/json" } });
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const form = (initial = spec) =>
  render(
    <TooltipProvider>
      <div style={{ width: 900, height: 900 }}>
        <WorkflowForm options={options} agents={agents} onSaved={vi.fn()} initial={{ spec: initial, version: null }} />
      </div>
    </TooltipProvider>,
  );
const step = (n: number) => screen.getByRole("group", { name: new RegExp(`Step ${n} ·`) });

describe("the new step kinds in the restricted format", () => {
  it("round-trip through the editable rows without losing a field", () => {
    const { steps, errors } = stepsFromRows(rowsFromSteps(spec.steps));
    expect(errors).toEqual({});
    expect(steps).toEqual(spec.steps);
  });

  it("report a body, a condition or a schema that is not JSON on their row", () => {
    const rows = rowsFromSteps(spec.steps);
    const each = rows[1];
    if (each.kind !== "foreach") throw new Error("foreach row");
    each.bodyText = "{oops";
    const ask = rows[4];
    if (ask.kind !== "input") throw new Error("input row");
    ask.schemaText = "[]";
    const { errors } = stepsFromRows(rows);
    expect(errors[each.key]).toMatch(/not valid JSON/);
    expect(errors[ask.key]).toMatch(/JSON object/);
  });

  it("preview as the platform steps the API compiles", () => {
    const byId = Object.fromEntries(compilePreview(spec).spec.steps.map((s) => [s.id, s]));
    expect(byId.each).toMatchObject({ type: "foreach", next: "again", body: { start: "one" } });
    expect(byId.again).toMatchObject({ type: "loop", max_iterations: 3, body: { start: "tick" } });
    expect(byId.ok).toMatchObject({ type: "approval", next: "ask" });
    expect(byId.ask).toMatchObject({ type: "input", next: "both" });
    expect(byId.stamp).toMatchObject({ type: "tool", next: null });
    expect(byId.open_item).toMatchObject({ type: "tool", tool_id: "import.todo", next: "end_gate" });
    expect(byId.end_gate).toMatchObject({ type: "branch", default: "ret_done" });
  });

  it("offer {{previous}} as the compiler does: not after an approval", () => {
    expect(placeholdersFor(spec.steps, 4)).not.toContain("{{steps.one}}");
    expect(placeholdersFor(spec.steps, 4)).toContain("{{previous}}"); // the loop before the approval
    expect(placeholdersFor(spec.steps, 5)).toContain("{{steps.ask}}");
  });

  it("put a refusal about a body step on the loop that holds it", () => {
    const refused = new ArchitectApiError(422, "agent_not_allowed: ghost", "agent_not_allowed", {});
    expect(Object.keys(problemsFor(refused, spec).byStep)).toEqual(["each"]);
  });
});

describe("WorkflowForm with the new kinds", () => {
  it("shows each kind and keeps every field on save", async () => {
    form();
    expect(step(2)).toHaveTextContent("For each");
    expect(within(step(2)).getByLabelText("Items")).toHaveValue("{{steps.draft}}");
    expect(within(step(3)).getByLabelText("Condition")).toHaveDisplayValue(/"op": "eq"/);
    expect(within(step(4)).getByLabelText("Question")).toHaveValue("Send it?");
    expect(within(step(5)).getByLabelText("Answer schema")).toHaveDisplayValue(/"type": "object"/);
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    await screen.findByText(/Saved as a draft/);
    expect((posted!.spec as WfSpec).steps).toEqual(
      spec.steps.map((s) => (s.kind === "tool" && Object.keys(s.params).length === 0 ? { kind: "tool", id: s.id, tool: s.tool } : s)),
    );
  });

  it("shows a todo as an open item that cannot be edited, only removed", () => {
    form();
    const todo = step(7);
    expect(todo).toHaveTextContent("n8n-nodes-base.code");
    expect(todo).toHaveTextContent("code_node");
    expect(todo).toHaveTextContent(/cannot be published/);
    fireEvent.click(screen.getByRole("button", { name: "Remove step 7" }));
    expect(screen.queryByText(/cannot be published/)).toBeNull();
  });

  it("adds a loop, an approval and an input step, and offers no todo to add", () => {
    form({ ...spec, steps: [] });
    for (const name of ["Add foreach step", "Add loop step", "Add approval step", "Add input step"]) {
      fireEvent.click(screen.getByRole("button", { name }));
    }
    expect(screen.queryByRole("button", { name: "Add todo step" })).toBeNull();
    expect(step(4)).toHaveTextContent("Input");
  });
});
