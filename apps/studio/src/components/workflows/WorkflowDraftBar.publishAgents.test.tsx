// Publishing a workflow whose agents are still drafts: the dialog lists them and publishes them with it.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom";

vi.mock("@/components/ui/Toaster", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { routes } from "@/lib/routes";
import type { Workflow, WorkflowSpec } from "@/lib/workflows";
import { WorkflowDraftBar } from "./WorkflowDraftBar";

const fetchMock = vi.fn();
const json = (status: number, body: unknown) =>
  Promise.resolve(new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));

const draft = {
  spec_version: 1,
  name: "Leads",
  input_schema: { type: "object" },
  start: "summary",
  steps: [{ id: "summary", type: "agent", agent_id: "a1", input: {} }],
} as unknown as WorkflowSpec;
const workflow: Workflow = { id: "w1", name: "Leads", draft_spec: draft, latest_version: null, revision: 5, archived: false };

const WRITER = { agent_id: "a1", slug: "writer", name: "Lead writer" };
const NOTHING = { unpublished_agents: [], unpublished_agent_drafts: [] };
const published = { workflow_id: "w1", version: 1, spec: draft, spec_hash: "h", created_at: "2026-12-01T00:00:00Z", created_by: "u", warnings: [] };

let check: () => Promise<Response>;
let post: () => Promise<Response>;
const posts = () => fetchMock.mock.calls.filter(([, init]) => init?.method === "POST").map(([, init]) => (init.body ? JSON.parse(String(init.body)) : null));

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer test");
  check = () => json(200, { unpublished_agents: [WRITER], unpublished_agent_drafts: [] });
  post = () => json(201, { ...published, published_agents: [{ ...WRITER, version: 1, warnings: [] }], unpublished_agent_drafts: [] });
  fetchMock.mockReset();
  fetchMock.mockImplementation((url: string, init?: RequestInit) => {
    if (init?.method === "POST") return post();
    if (String(url).endsWith("/publish-check")) return check();
    return json(200, workflow);
  });
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
});

async function openDialog() {
  render(<WorkflowDraftBar workflow={workflow} live={null} onChanged={vi.fn()} />);
  fireEvent.click(screen.getByTestId("workflow-publish"));
  return screen.findByRole("dialog");
}
const confirm = (dialog: HTMLElement) => within(dialog).getByRole("button", { name: "Publish v1" });

describe("publishing a workflow with draft agents", () => {
  it("lists the draft agents with links, offers to publish them (on by default) and publishes both", async () => {
    const dialog = await openDialog();
    const link = await within(dialog).findByRole("link", { name: "Lead writer" });
    expect(link).toHaveAttribute("href", routes.agentTab("a1", "editor"));
    expect(within(dialog).getByRole("checkbox", { name: "Publish these agents too" })).toBeChecked();
    fireEvent.click(confirm(dialog));
    const notice = await screen.findByTestId("workflow-published-notice");
    expect(posts()).toEqual([{ publish_agents: true }]);
    expect(notice).toHaveTextContent("Published v1.");
    expect(notice).toHaveTextContent("Also published: Lead writer v1");
  });

  it("cannot publish while the choice is off, since the drafts would refuse it", async () => {
    const dialog = await openDialog();
    fireEvent.click(await within(dialog).findByRole("checkbox", { name: "Publish these agents too" }));
    expect(confirm(dialog)).toBeDisabled();
    expect(dialog).toHaveTextContent("cannot be published while these agents are drafts");
    expect(posts()).toEqual([]);
  });

  it("offers nothing and sends no body when every agent is published, and names newer drafts that stay", async () => {
    check = () => json(200, { unpublished_agents: [], unpublished_agent_drafts: [{ ...WRITER, published_version: 2 }] });
    post = () => json(201, published);
    const dialog = await openDialog();
    expect(await within(dialog).findByTestId("publish-agent-drafts")).toHaveTextContent("Lead writer (v2)");
    expect(within(dialog).queryByRole("checkbox")).toBeNull();
    fireEvent.click(confirm(dialog));
    await screen.findByTestId("workflow-published-notice");
    expect(posts()).toEqual([null]);
  });

  it("after a refusal shows the agents that appeared since the dialog opened", async () => {
    let asked = 0;
    check = () => json(200, asked++ === 0 ? NOTHING : { unpublished_agents: [WRITER], unpublished_agent_drafts: [] });
    post = () => json(422, { detail: "step 'summary': agent 'a1' has no published version", code: "agent_not_published" });
    const dialog = await openDialog();
    await waitFor(() => expect(confirm(dialog)).toBeEnabled());
    fireEvent.click(confirm(dialog));
    expect(await within(dialog).findByRole("checkbox", { name: "Publish these agents too" })).toBeChecked();
    expect(within(dialog).getByTestId("confirm-dialog-error")).toHaveTextContent("has no published version");
  });

  it("still lets a publish through when the check cannot be read", async () => {
    check = () => json(500, { detail: "boom" });
    post = () => json(201, published);
    const dialog = await openDialog();
    await waitFor(() => expect(confirm(dialog)).toBeEnabled());
    fireEvent.click(confirm(dialog));
    await screen.findByTestId("workflow-published-notice");
    expect(posts()).toEqual([null]);
  });
});
