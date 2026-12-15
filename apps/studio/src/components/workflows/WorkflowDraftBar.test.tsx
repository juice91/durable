// The workflow page's draft notice, Review changes and confirmed publish.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom";

vi.mock("@/components/ui/Toaster", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import type { Workflow, WorkflowSpec, WorkflowVersion } from "@/lib/workflows";
import { draftDiffers, summarizeChanges } from "@/lib/workflowDraft";
import { WorkflowDraftBar } from "./WorkflowDraftBar";

const fetchMock = vi.fn();
const json = (status: number, body: unknown) =>
  Promise.resolve(new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));

const spec = (over: Record<string, unknown> = {}): WorkflowSpec =>
  ({
    spec_version: 1,
    name: "Posts",
    input_schema: { type: "object" },
    start: "fetch_posted",
    steps: [
      { id: "fetch_posted", type: "tool", tool_id: "http.request", next: "ignore_gate" },
      { id: "ignore_gate", type: "branch", cases: [], default: "fetch_posted" },
    ],
    ...over,
  }) as unknown as WorkflowSpec;

const version = (s: WorkflowSpec, v = 3): WorkflowVersion => ({ workflow_id: "w1", version: v, spec: s, spec_hash: "h", created_at: "2026-11-20T10:00:00Z", created_by: "u" });
const wf = (draft: WorkflowSpec, over: Partial<Workflow> = {}): Workflow => ({ id: "w1", name: "Posts", draft_spec: draft, latest_version: 3, revision: 5, archived: false, ...over });

const changedDraft = () =>
  spec({
    steps: [
      { id: "fetch_posted", type: "tool", tool_id: "http.request", next: "ignore_gate" },
      { id: "ignore_gate", type: "branch", cases: [], default: "cap_history_24h" },
      { id: "cap_history_24h", type: "tool", tool_id: "http.request", next: null },
    ],
  });

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer test");
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
});

describe("draft comparison", () => {
  it("ignores key order", () => {
    const a = spec();
    const reordered = JSON.parse(JSON.stringify({ steps: a.steps.map((s) => Object.fromEntries(Object.entries(s).reverse())), start: a.start, input_schema: a.input_schema, name: a.name, spec_version: 1 }));
    expect(draftDiffers(reordered, a)).toBe(false);
    expect(draftDiffers(changedDraft(), a)).toBe(true);
  });
  it("lists added, removed and changed steps", () => {
    const c = summarizeChanges(spec(), changedDraft());
    expect(c.added).toEqual(["cap_history_24h"]);
    expect(c.removed).toEqual([]);
    expect(c.changed).toEqual([{ id: "ignore_gate", fields: ["default fetch_posted → cap_history_24h"] }]);
    expect(summarizeChanges(changedDraft(), spec()).removed).toEqual(["cap_history_24h"]);
  });
});

/** Confirm the open dialog, once it has read the agents the draft runs. */
async function confirmPublish() {
  const button = within(await screen.findByRole("dialog")).getByRole("button", { name: "Publish v4" });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
}

describe("WorkflowDraftBar", () => {
  it("shows no notice when the draft equals the live spec in another key order", () => {
    const live = spec();
    const same = JSON.parse(JSON.stringify(live), (_k, v) => v);
    render(<WorkflowDraftBar workflow={wf({ ...same, steps: same.steps.map((s: object) => Object.fromEntries(Object.entries(s).reverse())) })} live={version(live)} onChanged={vi.fn()} />);
    expect(screen.queryByTestId("workflow-draft-notice")).toBeNull();
  });

  it("says Not published yet when there is no version", () => {
    render(<WorkflowDraftBar workflow={wf(spec(), { latest_version: null })} live={null} onChanged={vi.fn()} />);
    expect(screen.getByTestId("workflow-draft-notice")).toHaveTextContent("Not published yet");
    expect(screen.getByTestId("workflow-publish")).toHaveTextContent("Publish v1");
  });

  it("shows the notice and the change lists in Review changes, with a raw JSON toggle", async () => {
    render(<WorkflowDraftBar workflow={wf(changedDraft())} live={version(spec())} onChanged={vi.fn()} />);
    expect(screen.getByTestId("workflow-draft-notice")).toHaveTextContent("This workflow has unpublished changes (draft differs from v3)");
    fireEvent.click(screen.getByTestId("workflow-review-changes"));
    const sheet = await screen.findByTestId("workflow-review-sheet");
    expect(within(sheet).getByTestId("workflow-changes-added")).toHaveTextContent("Added steps: cap_history_24h");
    expect(within(sheet).getByTestId("workflow-changes-changed")).toHaveTextContent("Changed: ignore_gate (default fetch_posted → cap_history_24h)");
    expect(within(sheet).queryByTestId("workflow-raw-diff")).toBeNull();
    fireEvent.click(within(sheet).getByTestId("workflow-raw-toggle"));
    expect(within(sheet).getByTestId("workflow-raw-diff")).toHaveTextContent("cap_history_24h");
  });

  it("does not publish until confirmed, then reports the version and warnings and reloads", async () => {
    const onChanged = vi.fn();
    fetchMock.mockImplementation((url: string, init?: RequestInit) => {
      if (init?.method === "POST") return json(201, { ...version(changedDraft(), 4), warnings: [{ code: "cost_cap_unpriced_model", path: "steps.x", message: "Model is unpriced" }] });
      return json(200, wf(changedDraft()));
    });
    render(<WorkflowDraftBar workflow={wf(changedDraft())} live={version(spec())} onChanged={onChanged} />);
    fireEvent.click(screen.getByTestId("workflow-publish"));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Publish v4");
    expect(dialog).toHaveTextContent("Added steps: cap_history_24h");
    const posted = () => fetchMock.mock.calls.some(([, i]) => i?.method === "POST");
    expect(posted()).toBe(false);
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(posted()).toBe(false);
    fireEvent.click(screen.getByTestId("workflow-publish"));
    await confirmPublish();
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(fetchMock.mock.calls.some(([u, i]) => String(u).endsWith("/versions") && i?.method === "POST")).toBe(true);
    expect(screen.getByTestId("workflow-published-notice")).toHaveTextContent("Published v4");
    expect(screen.getByTestId("publish-warnings")).toHaveTextContent("Model is unpriced");
  });

  it("explains a 409: nothing to publish", async () => {
    const onChanged = vi.fn();
    fetchMock.mockImplementation((_u: string, init?: RequestInit) =>
      init?.method === "POST" ? json(409, { detail: "draft equals latest" }) : json(200, wf(changedDraft())));
    render(<WorkflowDraftBar workflow={wf(changedDraft())} live={version(spec())} onChanged={onChanged} />);
    fireEvent.click(screen.getByTestId("workflow-publish"));
    await confirmPublish();
    expect(await screen.findByTestId("workflow-publish-notice")).toHaveTextContent("Nothing to publish: the draft is the same as v3.");
    expect(onChanged).toHaveBeenCalled();
  });

  it("explains a 412: someone else changed it", async () => {
    const onChanged = vi.fn();
    fetchMock.mockImplementation((_u: string, init?: RequestInit) =>
      init?.method === "POST"
        ? json(412, { code: "revision_mismatch", detail: "changed", current_revision: 6, current: {} })
        : json(200, wf(changedDraft())));
    render(<WorkflowDraftBar workflow={wf(changedDraft())} live={version(spec())} onChanged={onChanged} />);
    fireEvent.click(screen.getByTestId("workflow-publish"));
    await confirmPublish();
    expect(await screen.findByTestId("workflow-publish-notice")).toHaveTextContent("Someone else changed this workflow");
    expect(onChanged).toHaveBeenCalled();
  });

  it("refuses to publish a draft edited since the page loaded", async () => {
    const onChanged = vi.fn();
    fetchMock.mockImplementation(() => json(200, wf(changedDraft(), { revision: 6 })));
    render(<WorkflowDraftBar workflow={wf(changedDraft())} live={version(spec())} onChanged={onChanged} />);
    fireEvent.click(screen.getByTestId("workflow-publish"));
    await confirmPublish();
    expect(await screen.findByTestId("workflow-publish-notice")).toHaveTextContent("Someone else changed this workflow");
    expect(fetchMock.mock.calls.some(([, i]) => i?.method === "POST")).toBe(false);
  });
});

const PIN = { server_id: "srv1", schema_hash: "abc", read_only: true };
const mcpStep = (id: string, over: Record<string, unknown> = {}) => ({ id, type: "mcp_tool", server: "docs", tool: "search", input: {}, next: null, ...over });
const loopOf = (inner: object) => ({ id: "each", type: "foreach", items: { $ref: "input.items" }, body: { start: "outer", steps: [{ id: "outer", type: "loop", body: { start: "look", steps: [inner] } }] }, next: null });
/** A spec with an MCP step at the top and one two loops deep; `pinned` is what publish stores. */
const mcpSpec = (pinned: boolean, over: { input?: Record<string, unknown>; tool?: string } = {}) => {
  const step = (id: string) => mcpStep(id, { ...over, ...(pinned ? { pin: PIN } : {}) });
  return spec({ start: "find", steps: [step("find"), loopOf(step("look"))] });
};

describe("publish pins are not part of the draft", () => {
  it("finds no difference and no changes, in loop bodies too", () => {
    expect(draftDiffers(mcpSpec(false), mcpSpec(true))).toBe(false);
    expect(draftDiffers(mcpSpec(true), mcpSpec(false))).toBe(false);
    expect(summarizeChanges(mcpSpec(true), mcpSpec(false)).total).toBe(0);
  });

  it("does not mutate its input", () => {
    const live = mcpSpec(true);
    const before = JSON.stringify(live);
    draftDiffers(mcpSpec(false), live);
    summarizeChanges(live, mcpSpec(false));
    expect(JSON.stringify(live)).toBe(before);
  });

  it("still counts an input field named pin", () => {
    const draft = mcpSpec(false, { input: { pin: "2" } });
    const live = mcpSpec(true, { input: { pin: "1" } });
    expect(draftDiffers(draft, live)).toBe(true);
    expect(summarizeChanges(live, draft).changed.map((c) => c.id)).toEqual(["find", "look"]);
  });

  it("lists only the real change next to a pin, in the summary and the raw diff", async () => {
    render(<WorkflowDraftBar workflow={wf(mcpSpec(false, { tool: "lookup" }))} live={version(mcpSpec(true))} onChanged={vi.fn()} />);
    expect(screen.getByTestId("workflow-draft-notice")).toHaveTextContent("unpublished changes");
    fireEvent.click(screen.getByTestId("workflow-review-changes"));
    const sheet = await screen.findByTestId("workflow-review-sheet");
    expect(within(sheet).getAllByTestId("workflow-changes-changed").map((e) => e.textContent)).toEqual([
      "Changed: find (tool search → lookup)",
      "Changed: look (tool search → lookup)",
    ]);
    fireEvent.click(within(sheet).getByTestId("workflow-raw-toggle"));
    const raw = within(sheet).getByTestId("workflow-raw-diff");
    expect(raw).toHaveTextContent("lookup");
    expect(raw).not.toHaveTextContent("schema_hash");
  });
});

describe("publishing an unchanged workflow again", () => {
  const bar = (over: Partial<React.ComponentProps<typeof WorkflowDraftBar>> = {}) =>
    render(<WorkflowDraftBar workflow={wf(mcpSpec(false))} live={version(mcpSpec(true))} onChanged={vi.fn()} {...over} />);
  const api = (post: () => Promise<Response>) =>
    fetchMock.mockImplementation((url: string, init?: RequestInit) => {
      if (init?.method === "POST") return post();
      return String(url).endsWith("/publish-check") ? json(200, { unpublished_agents: [], unpublished_agent_drafts: [] }) : json(200, wf(mcpSpec(false)));
    });

  it("shows a quiet line instead of the warning, and its button publishes", async () => {
    const onChanged = vi.fn();
    api(() => json(201, version(mcpSpec(true), 4)));
    bar({ onChanged });
    expect(screen.queryByTestId("workflow-draft-notice")).toBeNull();
    expect(screen.queryByTestId("workflow-review-changes")).toBeNull();
    expect(screen.getByTestId("workflow-republish-note")).toHaveTextContent(
      "No unpublished changes. If a tool of an MCP server changed, publish again to use its new schema.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Publish again" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("The draft has no changes since v3");
    expect(dialog).not.toHaveTextContent("0 added");
    expect(dialog).not.toHaveTextContent("No step or spec changes");
    await confirmPublish();
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(screen.getByTestId("workflow-published-notice")).toHaveTextContent("Published v4");
  });

  it("finds an MCP step inside loop bodies only", () => {
    const only = spec({ start: "each", steps: [loopOf(mcpStep("look"))] });
    bar({ workflow: wf(only), live: version(only) });
    expect(screen.getByTestId("workflow-republish-note")).toBeInTheDocument();
  });

  it("shows nothing without an MCP step", () => {
    bar({ workflow: wf(spec()), live: version(spec()) });
    expect(screen.queryByTestId("workflow-republish-note")).toBeNull();
    expect(screen.queryByTestId("workflow-draft-notice")).toBeNull();
  });

  it("shows nothing without the right to publish, or when archived", () => {
    bar({ canPublish: false });
    expect(screen.queryByTestId("workflow-republish-note")).toBeNull();
    cleanup();
    bar({ workflow: wf(mcpSpec(false), { archived: true }) });
    expect(screen.queryByTestId("workflow-republish-note")).toBeNull();
  });

  it("says plainly that nothing changed on a 409", async () => {
    const onChanged = vi.fn();
    api(() => json(409, { detail: "no changes since version 3" }));
    bar({ onChanged });
    fireEvent.click(screen.getByRole("button", { name: "Publish again" }));
    await confirmPublish();
    expect(await screen.findByTestId("workflow-publish-notice")).toHaveTextContent(
      "Nothing was published: nothing changed since v3, neither in the draft nor in the tools of the MCP servers.",
    );
    expect(onChanged).toHaveBeenCalled();
  });

  it("does not claim the tools are unchanged when another 409 refuses it", async () => {
    api(() => json(409, { detail: "concurrent publish, retry" }));
    bar();
    fireEvent.click(screen.getByRole("button", { name: "Publish again" }));
    await confirmPublish();
    expect(await screen.findByTestId("confirm-dialog-error")).toHaveTextContent("Could not publish: concurrent publish, retry");
  });
});
