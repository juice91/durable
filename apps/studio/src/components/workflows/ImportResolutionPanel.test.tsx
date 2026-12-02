/** An imported workflow's open items: ask the Architect, read the outcomes beside the diff, copy a proposal. */
import React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ImportResolutionPanel, POLL_MS } from "./ImportResolutionPanel";
import { ASK_LABEL, proposalMarkdown, type ImportResolutionState, type ResolutionItem } from "@/lib/workflowImports";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";

const open = { id: "todo:todo_1", kind: "todo" as const, step_ids: ["todo_1"], source_node_type: "n8n-nodes-base.acme", reason: "unmapped_node", service: null, reference: null, hint: null };
const proposal = {
  name: "acme.send", purpose: "Send a record to @everyone [here](http://x.example)", input_schema: { type: "object", description: "```" },
  output_schema: { type: "object" }, auth: "secret" as const, side_effects: "external_post" as const,
  replaces_nodes: ["n8n-nodes-base.acme"], gap: null, alternatives_rejected: [{ name: "http.request", why: "no documented API" }],
};
const item: ResolutionItem = { ...open, outcome: "not_possible", summary: "No tool does this.", change: null, route: null, gap: "gap.run_code", proposal, note: null };
const asked: ImportResolutionState = { workflow_id: "w1", open_items: [open], original: { steps: ["todo"] }, draft: { steps: ["todo"] }, resolution: null };
const running: ImportResolutionState = { ...asked, resolution: { id: "r1", run_id: "run-1", run_status: "waiting_approval", status: "running", complete: true, items: [], widens: [], changed: false, error: null } };
const done: ImportResolutionState = {
  ...asked, draft: { steps: ["http"] },
  resolution: { id: "r1", run_id: "run-1", run_status: "completed", status: "completed", complete: true, items: [item], widens: ["reaches a new host: api.example.com"], changed: true, error: null },
};

let calls: { url: string; method: string; body: unknown }[];
let answers: { status: number; body: unknown }[];

beforeEach(() => {
  process.env.NEXT_PUBLIC_EAP_DEV_TOKEN = "Bearer test";
  calls = [];
  answers = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url: String(url), method: init?.method ?? "GET", body: init?.body ? JSON.parse(String(init.body)) : null });
    const answer = answers.length > 1 ? answers.shift()! : answers[0];
    return new Response(JSON.stringify(answer.body), { status: answer.status, headers: { "Content-Type": "application/json" } });
  }));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("ImportResolutionPanel", () => {
  it("renders nothing for a workflow that was not imported", async () => {
    answers = [{ status: 404, body: { detail: "This workflow was not created by an import." } }];
    const { container } = render(<ImportResolutionPanel workflowId="w1" />);
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing for an answer that is not about an import", async () => {
    answers = [{ status: 200, body: {} }];
    const { container } = render(<ImportResolutionPanel workflowId="w1" />);
    await waitFor(() => expect(calls).toHaveLength(1));
    await act(async () => {});
    expect(container).toBeEmptyDOMElement();
  });

  it("asks the Architect, with installs only when ticked, then shows the run to approve", async () => {
    answers = [{ status: 200, body: asked }, { status: 202, body: running }];
    render(<ImportResolutionPanel workflowId="w1" />);
    fireEvent.click(await screen.findByRole("checkbox", { name: /install catalog MCP servers/ }));
    fireEvent.click(screen.getByRole("button", { name: ASK_LABEL }));
    expect(await screen.findByRole("link", { name: "Approvals" })).toBeInTheDocument();
    expect(calls[1]).toMatchObject({ method: "POST", body: { complete: true } });
    expect(calls[1].url).toContain("/api/v1/workflows/w1/import-resolution");
    expect(screen.queryByRole("button", { name: ASK_LABEL })).not.toBeInTheDocument();
  });

  it("reloads the page once the run has ended", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answers = [{ status: 200, body: running }, { status: 200, body: done }];
    const changed = vi.fn();
    render(<ImportResolutionPanel workflowId="w1" onChanged={changed} />);
    await screen.findByRole("link", { name: "Approvals" });
    await act(() => vi.advanceTimersByTimeAsync(POLL_MS));
    expect(await screen.findByText(/saved a new draft/)).toBeInTheDocument();
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("shows each outcome and proposal beside the diff, with no accessibility violations", async () => {
    answers = [{ status: 200, body: done }];
    const { container } = render(<ImportResolutionPanel workflowId="w1" />);
    expect(await screen.findByText("Not possible yet")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Tool proposal: acme.send" })).toBeInTheDocument();
    expect(screen.getByText("reaches a new host: api.example.com")).toBeInTheDocument();
    const diff = screen.getByRole("region", { name: "Diff from the imported draft" });
    expect(within(diff).getByText(/"http"/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy proposal acme.send as issue" })).toBeInTheDocument();
    await expectNoAxeViolations(container);
  }, AXE_TIMEOUT_MS);

  it("copies the proposal as Markdown and sends nothing", async () => {
    answers = [{ status: 200, body: done }];
    const write = vi.fn(async () => {});
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText: write } });
    render(<ImportResolutionPanel workflowId="w1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Copy proposal acme.send as issue" }));
    await waitFor(() => expect(write).toHaveBeenCalledWith(proposalMarkdown(item, proposal)));
    expect(calls).toHaveLength(1);
  });

  it("shows why asking was refused", async () => {
    answers = [{ status: 200, body: asked }, { status: 409, body: { detail: "The Architect's model is not a gateway model." } }];
    render(<ImportResolutionPanel workflowId="w1" />);
    fireEvent.click(await screen.findByRole("button", { name: ASK_LABEL }));
    expect(await screen.findByRole("alert")).toHaveTextContent("not a gateway model");
  });
});

describe("proposalMarkdown", () => {
  it("keeps the model's words inert", () => {
    const text = proposalMarkdown(item, proposal);
    expect(text).toContain("## Tool proposal: acme.send");
    expect(text).not.toContain("@everyone");
    expect(text).not.toContain("[here](");
    expect(text).toContain("````json"); // a longer fence than the content holds
    expect(text).toContain("- http.request: no documented API");
  });
});
