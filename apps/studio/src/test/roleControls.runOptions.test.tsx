// The draft, the model and its settings and "Act as user" need `edit` on the agent: someone who may only run it is not
// offered them, and options a link or an earlier visit carries are not sent.
import React from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  usePathname: () => "/agents/a1/chat",
  useParams: () => ({ id: "a1" }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));
vi.unmock("@/lib/permissions");

import { ChatTab } from "@/components/agentPage/ChatTab";
import { AgentVersionsPanel } from "@/components/agents/AgentVersionsPanel";
import { versionActions } from "@/components/agents/versionsTesting";
import { CHAT_PROTOCOL_STORAGE_KEY } from "@/components/chat/chatProtocol";
import { RunDialog } from "@/components/evals/RunDialog";
import { TooltipProvider } from "@/components/ui/Tooltip";
import { resetCapabilitiesForTests } from "@/lib/iam";
import { capabilitiesFor, explanationFor } from "./iamFixtures";
import { json, settle } from "./roleHarness";
import { optionsOf } from "./select";

const spec = {
  spec_version: 1, name: "Support", instructions: "Help.", model: { provider: "test", name: "echo" }, tools: [],
  memory: { working: { scope: "resource", template: "# Notes" } },
};
const AGENT = { id: "a1", name: "Support bot", latest_version: 1, draft_spec: { ...spec, instructions: "Help more." }, draft_dirty: true };
const VERSIONS = [{ id: "v1", agent_id: "a1", version: 1, spec, spec_hash: "0123456789abcdef", created_at: "2026-01-01T00:00:00Z" }];

/** `mayEdit` false: a runner of the agent (read and run, nothing more). */
function stub(mayEdit: boolean) {
  const posts: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: unknown, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname.endsWith("/iam/capabilities")) return json(capabilitiesFor("editor"));
    if (url.pathname.endsWith("/iam/explain")) {
      const q = url.searchParams;
      const answer = explanationFor("editor", q.get("kind") ?? "", q.get("id"), q.getAll("action"));
      return json({ ...answer, decisions: answer.decisions.map((d) => (d.action === "edit" ? { ...d, allowed: mayEdit } : d)) });
    }
    const path = url.pathname.replace(/^.*\/api\/v1/, "");
    if (init?.method === "POST") {
      const body = JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
      posts.push({ path, ...body });
      if (path === "/agents/a1/conversations") return json({ id: "c1", agent_id: "a1", resource_id: "zitadel:me", turn_count: 0 }, 201);
      return json({ detail: "stop here" }, 409);
    }
    if (path === "/agents/a1") return json(AGENT);
    if (path === "/agents/a1/versions") return json(VERSIONS);
    if (path === "/models") return json({ items: [] });
    if (path.endsWith("/request-context")) return json({ agent_id: "a1", version: 1, draft: false, fields: [], schema: { type: "object", properties: {} } });
    if (path.endsWith("/warnings")) return json({ version: 1, draft: false, warnings: [] });
    return json({ items: [], next_before: null, runs: [], messages: [] });
  }));
  return posts;
}

const inTooltips = (element: React.ReactElement) => <TooltipProvider>{element}</TooltipProvider>;
const valuesOf = (name: string) => optionsOf(screen.getByRole("combobox", { name })).map((o) => o.value);
const versionOptions = () => valuesOf("Version");

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  window.sessionStorage.clear();
  window.history.replaceState({}, "", "/");
  resetCapabilitiesForTests();
  vi.unstubAllGlobals();
});

async function chat() {
  render(inTooltips(<ChatTab agentId="a1" />));
  const box = await screen.findByRole("textbox", { name: "Message" });
  await waitFor(() => expect(box).not.toBeDisabled());
  await settle();
  return box;
}

describe("the chat of someone who may not edit the agent", () => {
  it("offers no draft, model, model settings or Act as user", async () => {
    stub(false);
    await chat();
    expect(screen.getByTestId("composer-chip-version")).toBeTruthy();
    expect(versionOptions()).not.toContain("draft");
    expect(screen.queryByTestId("composer-chip-model")).toBeNull();
    expect(screen.queryByTestId("composer-model-settings-button")).toBeNull();
    expect(screen.queryByTestId("composer-chip-act-as")).toBeNull();
  });

  it("sends none of the options a link names", async () => {
    window.history.replaceState({}, "", "/agents/a1/chat?version=draft&model=test:other");
    window.sessionStorage.clear();
    const posts = stub(false);
    const box = await chat();
    fireEvent.change(box, { target: { value: "Hello" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(posts.some((p) => String(p.path).endsWith("/runs"))).toBe(true));
    const turn = posts.find((p) => String(p.path).endsWith("/runs"))!;
    expect(turn.version ?? null).toBeNull();
    expect(turn.model ?? null).toBeNull();
    expect(turn.model_settings).toBeUndefined();
    expect(posts.find((p) => p.path === "/agents/a1/conversations")?.resource_id).toBeUndefined();
  });

  it("is offered all of them with edit", async () => {
    window.localStorage.setItem(CHAT_PROTOCOL_STORAGE_KEY, "native");
    stub(true);
    await chat();
    expect(versionOptions()).toContain("draft");
    expect(screen.getByTestId("composer-chip-model")).toBeTruthy();
    expect(screen.getByTestId("composer-model-settings-button")).toBeTruthy();
    expect(screen.getByTestId("composer-chip-act-as")).toBeTruthy();
  });
});

describe.each([false, true])("the other draft controls with edit %s", (mayEdit) => {
  it("lists Draft as an eval target only with edit", async () => {
    stub(mayEdit);
    const suite = { id: "s1", name: "smoke", agent_id: "a1", evaluators: [], case_count: 1 };
    render(inTooltips(
      <RunDialog target={{ kind: "agent", id: "a1", name: "Support bot" }} agent={AGENT as never} versions={VERSIONS as never}
        suite={suite as never} hasMemory={false} onStarted={vi.fn()} onClose={vi.fn()} />,
    ));
    await screen.findByTestId("eval-run-dialog");
    await settle();
    const values = valuesOf("Run against");
    expect(values.includes("draft")).toBe(mayEdit);
    expect(values).toContain("1");
  });

  it("offers Test in chat on the draft only with edit", async () => {
    stub(mayEdit);
    render(inTooltips(<AgentVersionsPanel agentId="a1" versions={VERSIONS as never} draftChanged />));
    await settle();
    expect((await versionActions("draft")).includes("Test in chat")).toBe(mayEdit);
    expect(await versionActions(1)).toContain("Test in chat");
  });
});
