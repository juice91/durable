/**
 * The agent page header's draft status and Publish, on every tab (not only inside the Editor).
 */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

const nav = vi.hoisted(() => ({ path: "/agents/a1/traces", push: vi.fn(), replace: vi.fn() }));
const may = vi.hoisted(() => ({ publish: true }));

vi.mock("next/navigation", () => ({
  usePathname: () => nav.path,
  useParams: () => ({ id: "a1" }),
  useRouter: () => ({ push: nav.push, replace: nav.replace, back: vi.fn(), prefetch: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  redirect: vi.fn(),
}));
vi.mock("@/lib/permissions", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/lib/permissions")>();
  return { ...original, usePermissions: () => ({ can: (action: string) => action !== "publish" || may.publish, loading: false }) };
});
vi.mock("@/lib/api", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/lib/api")>();
  return { ...original, api: { agents: { get: vi.fn(), list: vi.fn(), update: vi.fn() }, versions: { list: vi.fn(), create: vi.fn() } } };
});
vi.mock("@/components/agents/specSections", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/components/agents/specSections")>();
  return { ...original, fetchProcessorCatalog: vi.fn(() => new Promise(() => undefined)), fetchModels: vi.fn(() => new Promise(() => undefined)) };
});
vi.mock("@/lib/knowledge", () => ({ listKnowledgeBases: vi.fn(async () => []), listEmbeddingModels: vi.fn(async () => []) }));
vi.mock("@/lib/agentGrants", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/lib/agentGrants")>();
  return { ...original, getPublishGrants: vi.fn() };
});
vi.mock("@/lib/traces", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/lib/traces")>();
  return { ...original, listTraceRuns: vi.fn(async () => ({ items: [], next_before: null })) };
});

import { api, ApiError, type Agent, type AgentSpec, type AgentVersion } from "@/lib/api";
import { getPublishGrants } from "@/lib/agentGrants";
import { routes } from "@/lib/routes";
import { compareParam } from "@/lib/routes/agents";
import { FrameHarness, mockMatchMedia, setWindowWidth, TEST_WIDE_WIDTH, type MatchMediaControl } from "@/components/frame/frameTesting";
import { AgentLayout } from "./AgentLayout";
import { EditorTab } from "./EditorTab";
import { TracesTab } from "./TracesTab";

const specOf = (instructions: string): AgentSpec =>
  ({ spec_version: 1, name: "Lead writer", instructions, model: { provider: "openai", name: "gpt-4.1-mini" }, tools: [] }) as AgentSpec;
const versionOf = (version: number, spec: AgentSpec): AgentVersion => ({
  agent_id: "a1", version, spec, spec_hash: `h${version}`, created_at: "2026-11-14T00:00:00Z", created_by: "dev",
});

let agent: Agent;
let versions: AgentVersion[];
let media: MatchMediaControl;
let restoreWidth: () => void;

const draftOnly = () => {
  agent = { id: "a1", name: "Lead writer", draft_spec: specOf("Draft"), latest_version: null };
  versions = [];
};
const changed = () => {
  agent = { id: "a1", name: "Lead writer", draft_spec: specOf("Newer"), latest_version: 2, draft_dirty: true };
  versions = [versionOf(2, specOf("Live"))];
};
const clean = () => {
  agent = { id: "a1", name: "Lead writer", draft_spec: specOf("Live"), latest_version: 2, draft_dirty: false };
  versions = [versionOf(2, specOf("Live"))];
};

/** A publish the fake API accepts: the draft becomes the next version. */
function publishes(extra: object = {}) {
  vi.mocked(api.versions.create).mockImplementation(async () => {
    const created = versionOf((agent.latest_version ?? 0) + 1, agent.draft_spec);
    versions = [created, ...versions];
    agent = { ...agent, latest_version: created.version, draft_dirty: false };
    return { ...created, ...extra } as AgentVersion;
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  restoreWidth = setWindowWidth(TEST_WIDE_WIDTH);
  media = mockMatchMedia(true);
  window.localStorage.clear();
  may.publish = true;
  draftOnly();
  vi.mocked(api.agents.get).mockImplementation(async () => agent);
  vi.mocked(api.agents.list).mockImplementation(async () => [agent]);
  vi.mocked(api.versions.list).mockImplementation(async () => versions);
  vi.mocked(getPublishGrants).mockResolvedValue({ newly_uses: { mcp_servers: [], secrets: [] }, can_approve: true, message: null });
});

afterEach(() => {
  cleanup();
  media.restore();
  restoreWidth();
});

function open(tab: "traces" | "editor") {
  nav.path = tab === "traces" ? routes.agentTraces("a1") : routes.agentEditor("a1");
  window.history.replaceState({}, "", nav.path);
  return render(
    <FrameHarness>
      <AgentLayout agentId="a1">{tab === "traces" ? <TracesTab agentId="a1" /> : <EditorTab agentId="a1" />}</AgentLayout>
    </FrameHarness>,
  );
}

describe("agent page header publish", () => {
  it("a never-published agent says so on the Traces tab and publishes after the confirm dialog", async () => {
    publishes();
    open("traces");
    const bar = await screen.findByTestId("agent-draft-notice");
    expect(bar).toHaveTextContent("Not published yet: this agent has a draft only. Publish it to run it.");
    fireEvent.click(within(bar).getByRole("button", { name: "Publish v1" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish v1 of Lead writer?" });
    expect(api.versions.create).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Publish v1" }));
    expect(await screen.findByTestId("agent-published-notice")).toHaveTextContent("Published v1.");
    expect(api.versions.create).toHaveBeenCalledWith("a1");
    await waitFor(() => expect(screen.queryByTestId("agent-draft-notice")).toBeNull());
  });

  it("a draft that differs from the published version is named, with a link to review it", async () => {
    changed();
    open("traces");
    const bar = await screen.findByTestId("agent-draft-notice");
    expect(bar).toHaveTextContent("This agent has unpublished changes (draft differs from v2)");
    expect(within(bar).getByRole("link", { name: "Review changes" })).toHaveAttribute("href", routes.agentEditor("a1", { compare: compareParam(2, "draft") }));
    expect(within(bar).getByRole("button", { name: "Publish v3" })).toBeEnabled();
  });

  it("an agent whose draft is published has no draft bar", async () => {
    clean();
    open("traces");
    await screen.findByRole("heading", { level: 1, name: /Lead writer/ });
    await waitFor(() => expect(api.versions.list).toHaveBeenCalled());
    expect(screen.queryByTestId("agent-draft-notice")).toBeNull();
  });

  it("someone who may not publish sees the state but no button", async () => {
    may.publish = false;
    open("traces");
    const bar = await screen.findByTestId("agent-draft-notice");
    expect(within(bar).queryByRole("button", { name: /Publish/ })).toBeNull();
  });

  const SECRET_WARNING = {
    code: "secret_only_in_instructions", path: "instructions.crm_token",
    message: "The instructions name secret `crm_token`, but this agent has no access to it, so a call that uses it will be refused. Add it to the agent's secrets.",
  };

  it("the publish card warns about a secret only the instructions name, though nothing is newly granted", async () => {
    vi.mocked(getPublishGrants).mockResolvedValue({ newly_uses: { mcp_servers: [], secrets: [] }, can_approve: true, message: null, warnings: [SECRET_WARNING] });
    open("traces");
    fireEvent.click(await screen.findByTestId("agent-publish"));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByTestId("publish-warnings")).toHaveTextContent("Add it to the agent's secrets.");
    expect(within(dialog).queryByTestId("agent-publish-grants")).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Publish v1" })).toBeEnabled(); // a warning blocks nothing
  });

  it("the Editor tab shows the draft's warnings", async () => {
    agent = { ...agent, warnings: [SECRET_WARNING] };
    open("editor");
    const warnings = await screen.findByTestId("publish-warnings");
    expect(warnings).toHaveTextContent("Draft warnings");
    expect(warnings).toHaveTextContent("crm_token");
  });

  it("publish warnings are shown after publishing", async () => {
    publishes({ warnings: [{ code: "unpriced_model", message: "The model has no price", path: "model" }] });
    open("traces");
    fireEvent.click(await screen.findByTestId("agent-publish"));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Publish v1" }));
    expect(await screen.findByTestId("agent-published-notice")).toHaveTextContent("The model has no price");
  });

  it("a refused publish keeps the dialog open with the reason", async () => {
    vi.mocked(api.versions.create).mockRejectedValue(new ApiError(422, "tool 'x' is not registered"));
    open("traces");
    fireEvent.click(await screen.findByTestId("agent-publish"));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Publish v1" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("'x' is not registered");
  });

  it("on the Editor tab the header's button is the only Publish, and it shows the editor's own notice", async () => {
    publishes();
    open("editor");
    await screen.findByTestId("agent-editor-tab");
    fireEvent.click(await screen.findByTestId("agent-publish"));
    expect(screen.queryByRole("button", { name: "Publish" })).toBeNull();
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Publish v1" }));
    expect(await screen.findByText("Version 1 published")).toBeInTheDocument();
    expect(api.versions.create).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByTestId("agent-draft-notice")).toBeNull());
  });

  it("on the Editor tab unsaved edits disable the header's Publish", async () => {
    open("editor");
    const publish = await screen.findByTestId("agent-publish");
    await waitFor(() => expect(publish).toBeEnabled());
    fireEvent.change(await screen.findByDisplayValue("Lead writer"), { target: { value: "Lead writer 2" } });
    await waitFor(() => expect(screen.getByTestId("agent-publish")).toBeDisabled());
  });

  it("on the Editor tab unsaved edits to a published agent already show the bar, disabled", async () => {
    clean();
    open("editor");
    fireEvent.change(await screen.findByDisplayValue("Lead writer"), { target: { value: "Lead writer 2" } });
    expect(await screen.findByTestId("agent-publish")).toBeDisabled();
    expect(screen.getByTestId("agent-draft-notice")).toHaveTextContent("This agent has unsaved edits. Save the draft to publish them.");
  });

  it("the confirm dialog says what publishing would newly grant, a memory store included", async () => {
    const message = "This version newly uses memory store `facts` (read and write). Approving grants them.";
    vi.mocked(getPublishGrants).mockResolvedValue({ newly_uses: { mcp_servers: [], secrets: [], memory_stores: [{ name: "facts", mode: "read_write" }] }, can_approve: true, message });
    open("traces");
    fireEvent.click(await screen.findByTestId("agent-publish"));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByTestId("agent-publish-grants")).toHaveTextContent(message);
    expect(getPublishGrants).toHaveBeenCalledWith("agent", "a1", expect.anything());
    expect(within(dialog).getByRole("button", { name: "Publish v1" })).toBeEnabled();
  });

  it("someone who may not grant it is told an admin must publish, and cannot confirm", async () => {
    vi.mocked(getPublishGrants).mockResolvedValue({ newly_uses: { mcp_servers: [], secrets: [], memory_stores: [{ name: "facts", mode: "read" }] }, can_approve: false, message: "This version newly uses memory store `facts` (read). Approving grants them." });
    open("traces");
    fireEvent.click(await screen.findByTestId("agent-publish"));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByTestId("agent-publish-grants")).toHaveTextContent("An admin must publish this version.");
    expect(within(dialog).getByRole("button", { name: "Publish v1" })).toBeDisabled();
  });
});
