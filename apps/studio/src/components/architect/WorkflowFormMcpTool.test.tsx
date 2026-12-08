/** The workflow form and the `mcp_tool` step of the restricted format: one tool of a registered MCP server. */
import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/Tooltip";
import { WorkflowForm } from "./WorkflowForm";
import { ArchitectApiError, compilePreview, problemsFor, rowsFromSteps, stepsFromRows, type WfSpec } from "@/lib/architect-workflow";
import { chooseOption } from "@/test/select";

const options = {
  tools: [],
  agents: [{ id: "writer", name: "Writer" }],
  mcp_servers: [
    { id: "tracker", name: "tracker", tools: ["create_issue", "close_issue"] },
    { id: "notes", name: "notes", tools: ["add_note"] },
  ],
};
const agents = [{ id: "writer", name: "Writer", versions: 1, archived: false }];

const spec: WfSpec = {
  name: "File it",
  id: "file-it",
  description: "",
  input_description: "A title.",
  steps: [
    { kind: "mcp_tool", id: "file", server: "tracker", tool: "create_issue", params: { title: "{{input}}" }, on_error: "continue" },
    {
      kind: "parallel", id: "both",
      branches: [
        { kind: "mcp_tool", id: "close", server: "tracker", tool: "close_issue", params: {} },
        { kind: "mcp_tool", id: "note", tool: "add_note", params: {} },
      ],
    },
    { kind: "agent", id: "final", agent: "writer", prompt: "{{steps.file}}" },
  ],
};

let posted: { spec: { steps: Record<string, unknown>[] } } | null;
beforeEach(() => {
  process.env.NEXT_PUBLIC_EAP_DEV_TOKEN = "Bearer test";
  vi.stubGlobal("DOMMatrixReadOnly", class { m22 = 1; });
  posted = null;
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    posted = init?.body ? JSON.parse(String(init.body)) : null;
    return new Response(JSON.stringify({ id: "file-it", workflow_id: "wf-1", version: null, published: false, warnings: [] }),
      { status: 200, headers: { "Content-Type": "application/json" } });
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const form = (initial: WfSpec) =>
  render(
    <TooltipProvider>
      <div style={{ width: 900, height: 900 }}>
        <WorkflowForm options={options} agents={agents} onSaved={vi.fn()} initial={{ spec: initial, version: null }} />
      </div>
    </TooltipProvider>,
  );
const step = (n: number) => screen.getByRole("group", { name: new RegExp(`Step ${n} ·`) });
const save = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(posted).not.toBeNull());
  return posted!.spec.steps;
};

describe("the mcp_tool step in the restricted format", () => {
  it("round-trips through the editable rows without losing a field", () => {
    const { steps, errors } = stepsFromRows(rowsFromSteps(spec.steps));
    expect(errors).toEqual({});
    expect(steps).toEqual(spec.steps);
  });

  it("previews as an MCP tool step", () => {
    const preview = compilePreview(spec);
    expect(preview.spec.steps[0]).toMatchObject({ id: "file", type: "mcp_tool", server: "tracker", tool: "create_issue" });
    expect(preview.spec.steps.find((s) => s.id === "note")).toMatchObject({ type: "mcp_tool", tool: "add_note" });
  });

  it("puts a refused server or tool, and a refused placeholder, on its step", () => {
    const refused = (message: string) => problemsFor(new ArchitectApiError(422, message), spec);
    expect(refused("mcp_tool_not_allowed: tracker/close_issue").byStep.close?.[0]).toContain("tracker/close_issue");
    expect(refused("placeholder_not_whole_value: param 'title'").byStep.file).toHaveLength(1);
  });

  it("edits the server, the tool and the parameters, and saves them", async () => {
    form({ ...spec, steps: [spec.steps[0]] });
    const row = within(step(1));
    await chooseOption(row.getByLabelText("MCP server"), "notes");
    await chooseOption(row.getByLabelText("Tool"), "add_note");
    fireEvent.change(row.getByLabelText("Parameters"), { target: { value: "" } });
    expect(await save()).toEqual([{ kind: "mcp_tool", id: "file", server: "notes", tool: "add_note", on_error: "continue" }]);
  });

  it("adds a step; a step without a server saves without one", async () => {
    form({ ...spec, steps: [{ kind: "mcp_tool", id: "note", tool: "add_note", params: {} }] });
    expect(within(step(1)).getByLabelText("MCP server")).toHaveTextContent("Choose a server");
    expect(within(step(1)).getByLabelText("Tool")).toHaveTextContent("add_note");
    fireEvent.click(screen.getByRole("button", { name: "Add mcp_tool step" }));
    expect(step(2)).toHaveAccessibleName(/MCP tool/);
    const steps = await save();
    expect(steps[0]).toEqual({ kind: "mcp_tool", id: "note", tool: "add_note" });
    expect(steps[1]).toEqual({ kind: "mcp_tool", id: "mcp_1", tool: "" });
  });
});
