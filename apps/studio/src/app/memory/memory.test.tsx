/**
 * Shared memory stores (docs/memory/shared-memory.md): the list (rows, archived toggle, create with the model picker,
 * empty state) and a store's page (edit with If-Match, archive, records with the inactive toggle and paging, the record
 * drawer with provenance and Forget, the Access tab's agent grants). The API is an in-memory `fetch` stub.
 */
import React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// This suite asks the real permission answers (the setup file otherwise allows everything).
vi.unmock("@/lib/permissions");
const params = vi.hoisted(() => ({ id: "s1" }));
vi.mock("next/navigation", async () => {
  const mod = (await import("@/test/nextRouterMock")).navigationModule;
  return { ...mod, useParams: () => params };
});

import { nextRouter } from "@/test/nextRouterMock";
import { KeyboardHarness } from "@/components/shortcuts/shortcutsTesting";
import { resetCapabilitiesForTests } from "@/lib/iam";
import { forgetRevisions } from "@/lib/revisions";
import MemoryStoresPage from "./page";
import MemoryStorePage from "./[id]/page";

const T0 = "2026-11-14T10:00:00Z";

function store(extra: Record<string, unknown> = {}) {
  return {
    id: "s1", name: "Customer facts", description: "What we know", embedding_model: "test:hash", dimensions: 1536,
    archived: false, revision: 3, created_by: "dev", created_at: T0, updated_at: T0, ...extra,
  };
}

function record(id: string, extra: Record<string, unknown> = {}) {
  return {
    id, store_id: "s1", subject: "customer:42", content: `fact ${id}`, valid_from: T0, invalidated_at: null, superseded_by: null,
    active: true, writer_kind: "agent", writer_id: "a1", run_id: "run-1", conversation_id: "c1", turn: 2, resource_id: "user-7",
    source: "tool", trust: "internal", embedding_model: "test:hash", created_at: T0, ...extra,
  };
}

const MODELS = { items: [{ id: "test:hash", provider: "test", name: "hash", dimensions: 1536, wildcard: false }] };

const caps = (features: string[]) => ({
  mode: "dev", identity: [], policy: { name: "p", transitional: false, features }, membership: null, actions: [],
  me: { subject: "dev", email: null, tenant_id: "t1", kind: "user", roles: ["admin"], provider: "dev" },
});

type Reply = { status?: number; body?: unknown } | undefined;
type Handler = (url: URL, body: any, headers: Headers) => Reply;
let table: Array<[RegExp, string, Handler]>;
let requests: Array<{ method: string; path: string; url: URL; body: any; headers: Headers }>;
const on = (method: string, path: RegExp, handler: Handler) => table.unshift([path, method, handler]);
const sent = (method: string, path: RegExp) => requests.filter((r) => r.method === method && path.test(r.path));

beforeEach(() => {
  resetCapabilitiesForTests();
  forgetRevisions();
  nextRouter.reset(["/memory/s1"]);
  params.id = "s1";
  table = [];
  requests = [];
  on("GET", /^\/iam\/capabilities$/, () => ({ body: caps([]) }));
  on("GET", /^\/memory-stores$/, (url) => ({
    body: { items: url.searchParams.get("include_archived") === "true" ? [store(), store({ id: "s2", name: "Old store", archived: true })] : [store()] },
  }));
  on("GET", /^\/memory-stores\/s1$/, () => ({ body: store() }));
  on("GET", /^\/memory-stores\/s1\/records$/, (url) => {
    if (url.searchParams.get("cursor") === "next") return { body: { items: [record("r3")], next_cursor: null } };
    const items = [record("r1"), ...(url.searchParams.get("include_inactive") === "true"
      ? [record("r0", { active: false, invalidated_at: T0, superseded_by: "r1" }), record("r9", { active: false, invalidated_at: T0 })]
      : [])];
    return { body: { items, next_cursor: "next" } };
  });
  on("GET", /^\/memory-stores\/s1\/records\/r1$/, () => ({ body: record("r1", { content: "<img src=x onerror=alert(1)> **likes tea**" }) }));
  on("GET", /^\/memory-stores\/s1\/records\/r0$/, () => ({ body: record("r0", { active: false, invalidated_at: T0, superseded_by: "r1" }) }));
  on("GET", /^\/embedding-models$/, () => ({ body: MODELS }));
  on("GET", /^\/agents$/, () => ({ body: [{ id: "a1", name: "Support bot" }, { id: "a2", name: "Sales bot" }] }));
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer test");
  vi.stubGlobal("fetch", vi.fn(async (input: string, init: RequestInit = {}) => {
    const url = new URL(input, "http://localhost");
    const path = url.pathname.replace(/^\/api\/v1/, "");
    const method = (init.method ?? "GET").toUpperCase();
    const body = init.body ? JSON.parse(String(init.body)) : undefined;
    const headers = new Headers(init.headers);
    requests.push({ method, path, url, body, headers });
    for (const [re, m, handler] of table) {
      if (m === method && re.test(path)) {
        const result = handler(url, body, headers) ?? {};
        const status = result.status ?? 200;
        return new Response(status === 204 ? null : JSON.stringify(result.body ?? {}), { status, headers: { "content-type": "application/json" } });
      }
    }
    return new Response(JSON.stringify({ items: [], next_before: null }), { status: 200, headers: { "content-type": "application/json" } });
  }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

const list = () => render(<KeyboardHarness><MemoryStoresPage /></KeyboardHarness>);
const detail = (search = "") => {
  nextRouter.reset([`/memory/s1${search}`]);
  return render(<KeyboardHarness><MemoryStorePage /></KeyboardHarness>);
};

describe("/memory", () => {
  it("lists the stores with a link to each; archived ones appear only when asked for", async () => {
    list();
    const row = await screen.findByTestId("memory-store-row");
    expect(within(row).getByRole("link", { name: "Customer facts" })).toHaveAttribute("href", "/memory/s1");
    expect(row).toHaveTextContent("What we know");
    expect(screen.queryByText("Old store")).toBeNull();
    fireEvent.click(screen.getByRole("switch", { name: "Show archived" }));
    expect(await screen.findByText("Old store")).toBeInTheDocument();
    expect(screen.getByText("Archived")).toBeInTheDocument();
  });

  it("does not call the list empty when Show archived takes away the rows a search was on", async () => {
    on("GET", /^\/memory-stores$/, (url) => ({ body: { items: url.searchParams.get("include_archived") === "true" ? [store({ id: "s2", name: "Old store", archived: true })] : [] } }));
    list();
    await screen.findByText("No memory stores yet");
    const archived = screen.getByRole("switch", { name: "Show archived" });
    fireEvent.click(archived);
    await screen.findByText("Old store");
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "old" } });
    fireEvent.click(archived);
    await waitFor(() => expect(screen.queryByText("Old store")).toBeNull());
    expect(await screen.findByTestId("datalist-no-match")).toHaveTextContent("No matching results.");
    expect(screen.queryByText("No memory stores yet")).toBeNull();
  });

  it("explains what a store is while there is none", async () => {
    on("GET", /^\/memory-stores$/, () => ({ body: { items: [] } }));
    list();
    expect(await screen.findByText("No memory stores yet")).toBeInTheDocument();
    expect(screen.getByText(/holds facts that more than one agent may read and write/)).toBeInTheDocument();
  });

  it("creates a store with a name, a description and an embedding model, then opens it", async () => {
    nextRouter.reset(["/memory"]);
    on("POST", /^\/memory-stores$/, () => ({ status: 201, body: store({ id: "s9" }) }));
    list();
    await screen.findByTestId("memory-store-row");
    fireEvent.click(screen.getByTestId("memory-store-new"));
    const dialog = await screen.findByTestId("memory-store-dialog");
    const submit = within(dialog).getByTestId("memory-store-submit");
    expect(submit).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText("Name"), { target: { value: " Facts " } });
    fireEvent.change(within(dialog).getByLabelText(/Description/), { target: { value: "Shared facts" } });
    const picker = within(dialog).getByTestId("memory-store-embedding-model");
    await waitFor(() => expect(picker).not.toBeDisabled());
    fireEvent.change(picker, { target: { value: "test:hash" } });
    fireEvent.click(submit);
    await waitFor(() => expect(sent("POST", /^\/memory-stores$/)).toHaveLength(1));
    expect(sent("POST", /^\/memory-stores$/)[0].body).toEqual({ name: "Facts", description: "Shared facts", embedding_model: "test:hash" });
    await act(() => nextRouter.settle());
    expect(nextRouter.url).toBe("/memory/s9");
  });
});

describe("/memory/:id", () => {
  it("edits name and description with If-Match; a stale save shows the conflict notice and Overwrite resends", async () => {
    let calls = 0;
    on("PATCH", /^\/memory-stores\/s1$/, () => {
      calls += 1;
      return calls === 1
        ? { status: 412, body: { code: "revision_mismatch", detail: "changed", current_revision: 4, current: store({ revision: 4, name: "Theirs" }) } }
        : { body: store({ revision: 5, name: "Mine" }) };
    });
    detail();
    fireEvent.click(await screen.findByTestId("memory-store-edit"));
    const dialog = await screen.findByTestId("memory-store-dialog");
    expect(within(dialog).queryByTestId("memory-store-embedding-model")).toBeNull(); // fixed at creation
    fireEvent.change(within(dialog).getByLabelText("Name"), { target: { value: "Mine" } });
    fireEvent.change(within(dialog).getByLabelText(/Description/), { target: { value: "" } });
    fireEvent.click(within(dialog).getByTestId("memory-store-submit"));
    expect(await within(dialog).findByTestId("conflict-notice")).toHaveTextContent("Someone else changed this");
    expect(sent("PATCH", /./)[0].headers.get("If-Match")).toBe('"3"');
    expect(sent("PATCH", /./)[0].body).toEqual({ name: "Mine", description: null });
    fireEvent.click(within(dialog).getByTestId("conflict-overwrite"));
    await waitFor(() => expect(sent("PATCH", /./)).toHaveLength(2));
    expect(sent("PATCH", /./)[1].headers.get("If-Match")).toBe('"4"');
    await waitFor(() => expect(screen.queryByTestId("memory-store-dialog")).toBeNull());
  });

  it("archives after a confirmation", async () => {
    on("POST", /^\/memory-stores\/s1\/archive$/, () => ({ body: store({ archived: true }) }));
    detail();
    fireEvent.click(await screen.findByTestId("memory-store-archive"));
    const dialog = await screen.findByRole("dialog", { name: "Archive Customer facts?" });
    expect(sent("POST", /archive$/)).toHaveLength(0);
    fireEvent.click(within(dialog).getByRole("button", { name: "Archive" }));
    expect(await screen.findByTestId("memory-store-archived")).toBeInTheDocument();
    expect(screen.queryByTestId("memory-store-archive")).toBeNull();
    expect(screen.queryByTestId("memory-store-edit")).toBeNull();
  });

  it("someone who may neither edit nor archive is offered neither, and no Forget", async () => {
    on("GET", /^\/iam\/capabilities$/, () => ({ body: caps(["explain"]) }));
    on("GET", /^\/iam\/explain$/, (url) => ({
      body: { supported: true, kind: "memory_store", id: "s1", roles: ["viewer"], decisions: url.searchParams.getAll("action").map((action) => ({ action, allowed: false, reason: "no_permission", needed: null })) },
    }));
    detail("?record=r1");
    const sheet = await screen.findByTestId("memory-record-sheet");
    expect(await within(sheet).findByTestId("memory-record-content")).toBeInTheDocument();
    expect(await screen.findByTestId("why-not")).toBeInTheDocument(); // the refusals are in
    expect(within(sheet).queryByTestId("memory-record-forget")).toBeNull();
    expect(screen.queryByTestId("memory-store-edit")).toBeNull();
    expect(screen.queryByTestId("memory-store-archive")).toBeNull();
  });

  it("lists active records with writer and run; the toggle adds superseded and forgotten ones; more pages load", async () => {
    detail();
    const rows = await screen.findAllByTestId("memory-record-row");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("fact r1");
    expect(rows[0]).toHaveTextContent("customer:42");
    expect(rows[0]).toHaveTextContent("internal");
    await waitFor(() => expect(within(rows[0]).getByRole("link", { name: "Support bot" })).toHaveAttribute("href", "/agents/a1"));
    expect(within(rows[0]).getByTestId("memory-record-run")).toHaveAttribute("href", expect.stringContaining("run-1"));
    expect(sent("GET", /records$/)[0].url.searchParams.get("include_inactive")).toBeNull();

    fireEvent.click(screen.getByTestId("memory-records-more"));
    await waitFor(() => expect(screen.getAllByTestId("memory-record-row")).toHaveLength(2));

    fireEvent.click(screen.getByRole("switch", { name: "Include inactive" }));
    await waitFor(() => expect(screen.getAllByTestId("memory-record-row")).toHaveLength(3));
    expect(sent("GET", /records$/).at(-1)!.url.searchParams.get("include_inactive")).toBe("true");
    const superseded = screen.getAllByTestId("memory-record-row").find((r) => r.textContent!.includes("fact r0"))!;
    expect(superseded).toHaveTextContent("Superseded");
    expect(within(superseded).getByRole("link", { name: /Replaced by/ })).toHaveAttribute("href", "/memory/s1?record=r1");
    expect(screen.getAllByTestId("memory-record-row").find((r) => r.textContent!.includes("fact r9"))).toHaveTextContent("Forgotten");
  });

  it("the drawer shows the full content as plain text with its provenance, and Forget asks first", async () => {
    on("DELETE", /^\/memory-stores\/s1\/records\/r1$/, () => ({ status: 204 }));
    detail("?record=r1");
    const sheet = await screen.findByTestId("memory-record-sheet");
    const content = await within(sheet).findByTestId("memory-record-content");
    expect(content).toHaveTextContent("<img src=x onerror=alert(1)> **likes tea**");
    expect(content.querySelector("img")).toBeNull();
    for (const fact of ["customer:42", "c1", "user-7", "tool", "internal", "test:hash"]) expect(sheet).toHaveTextContent(fact);
    fireEvent.click(await within(sheet).findByTestId("memory-record-forget"));
    const confirm = await screen.findByRole("dialog", { name: "Forget this record?" });
    expect(sent("DELETE", /./)).toHaveLength(0);
    const listed = sent("GET", /records$/).length;
    fireEvent.click(within(confirm).getByRole("button", { name: "Forget" }));
    await waitFor(() => expect(sent("DELETE", /records\/r1$/)).toHaveLength(1));
    await waitFor(() => expect(sent("GET", /records$/).length).toBeGreaterThan(listed));
  });

  it("an inactive record links to its successor and offers no Forget", async () => {
    detail("?record=r0");
    const sheet = await screen.findByTestId("memory-record-sheet");
    expect(await within(sheet).findByRole("link", { name: "r1" })).toHaveAttribute("href", "/memory/s1?record=r1");
    expect(within(sheet).queryByTestId("memory-record-forget")).toBeNull();
  });

  it("says when the store does not exist", async () => {
    on("GET", /^\/memory-stores\/s1$/, () => ({ status: 404, body: { detail: "Memory store not found" } }));
    detail();
    expect(await screen.findByTestId("memory-store-not-found")).toBeInTheDocument();
  });
});

describe("/memory/:id?tab=access", () => {
  function grants(canManage: boolean) {
    on("GET", /^\/iam\/capabilities$/, () => ({ body: caps(["grants"]) }));
    on("GET", /^\/iam\/access\/memory_store\/s1$/, () => ({
      body: { resource: { kind: "memory_store", id: "s1" }, supported: true, can_manage: canManage, relations: [{ relation: "viewer", roles: [] }], grants: [], used_by: [{ kind: "agent", id: "a1" }] },
    }));
    on("GET", /^\/agents\/a1\/access$/, () => ({
      body: { subject: { kind: "agent", id: "a1" }, supported: true, enforced: true, can_manage: canManage, options: null, grants: [{ kind: "memory_store", id: "s1", name: "Customer facts", access: "write", credentials: [], used_by_latest: true }] },
    }));
    on("POST", /^\/agents\/a2\/grants$/, () => ({ body: {} }));
    on("DELETE", /^\/agents\/a1\/grants$/, () => ({ status: 204 }));
  }

  it("shows people's access and which agents may read or write, once", async () => {
    grants(false);
    detail("?tab=access");
    expect(await screen.findByTestId("resource-access")).toBeInTheDocument();
    const row = await screen.findByTestId("memory-agent-grant-a1");
    expect(row).toHaveTextContent("Support bot");
    await waitFor(() => expect(row).toHaveTextContent("Read and write"));
    expect(screen.queryByTestId("access-used-by")).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove Support bot" })).toBeNull();
    expect(screen.queryByTestId("memory-agent-add")).toBeNull();
  });

  it("lets an admin grant another agent a mode and remove a grant", async () => {
    grants(true);
    detail("?tab=access");
    const add = await screen.findByTestId("memory-agent-add");
    const agent = await within(add).findByRole("combobox", { name: "Agent" });
    fireEvent.click(agent);
    expect(screen.queryByRole("option", { name: "Support bot" })).toBeNull(); // already granted
    fireEvent.click(await screen.findByRole("option", { name: "Sales bot" }));
    fireEvent.click(within(add).getByRole("combobox", { name: "Mode" }));
    fireEvent.click(await screen.findByRole("option", { name: "Read and write" }));
    fireEvent.click(within(add).getByRole("button", { name: "Add agent" }));
    await waitFor(() => expect(sent("POST", /^\/agents\/a2\/grants$/)).toHaveLength(1));
    expect(sent("POST", /^\/agents\/a2\/grants$/)[0].body).toEqual({ kind: "memory_store", name: "s1", access: "write" });
    fireEvent.click(await screen.findByRole("button", { name: "Remove Support bot" }));
    await waitFor(() => expect(sent("DELETE", /^\/agents\/a1\/grants$/)).toHaveLength(1));
    const removed = sent("DELETE", /^\/agents\/a1\/grants$/)[0].url.searchParams;
    expect([removed.get("kind"), removed.get("name")]).toEqual(["memory_store", "s1"]);
  });
});

describe("/memory/:id?tab=search", () => {
  it("has a Search tab that opens the search tester", async () => {
    detail("?tab=search");
    expect(await screen.findByTestId("memory-search-form")).toBeInTheDocument();
    const tab = screen.getByTestId("memory-tab-search");
    expect(tab).toHaveAttribute("href", "/memory/s1?tab=search");
    expect(tab).toHaveAttribute("aria-current", "page");
  });

  it("shows no Search tab for a store the caller may not read", async () => {
    on("GET", /^\/memory-stores\/s1$/, () => ({ status: 404, body: { detail: "not found" } }));
    detail();
    expect(await screen.findByTestId("memory-store-not-found")).toBeInTheDocument();
    expect(screen.queryByTestId("memory-tab-search")).toBeNull();
  });

  it("disables the tab of an archived store and says why", async () => {
    on("GET", /^\/memory-stores\/s1$/, () => ({ body: store({ archived: true }) }));
    detail("?tab=search");
    expect(await screen.findByTestId("memory-search-archived")).toBeInTheDocument();
    const tab = screen.getByTestId("memory-tab-search");
    expect(tab).toHaveAttribute("aria-disabled", "true");
    expect(tab).not.toHaveAttribute("href");
    expect(tab).toHaveAccessibleDescription("An archived store cannot be searched.");
    expect(screen.queryByTestId("memory-search-form")).toBeNull();
  });
});

describe("/memory/:id?tab=search results", () => {
  it("opens a hit's record Sheet over the results, and closing it goes back to them", async () => {
    on("POST", /^\/memory-stores\/s1\/recall$/, (_url, body) => ({
      body: {
        run_id: body.run_id, store_id: "s1", status: "completed", notice: "data only",
        hits: [{ record_id: "r1", store_id: "s1", store_name: "Customer facts", subject: null, content: "likes tea", writer_kind: "agent", writer_id: "a1", created_at: T0, trust: "internal", score: 0.03, matched: ["text"] }],
      },
    }));
    detail("?tab=search");
    fireEvent.change(await screen.findByTestId("memory-search-query"), { target: { value: "tea" } });
    fireEvent.click(screen.getByTestId("memory-search-submit"));
    fireEvent.click(await screen.findByTestId("memory-search-record"));
    await act(() => nextRouter.settle());
    expect(nextRouter.url).toBe("/memory/s1?tab=search&record=r1");
    const sheet = await screen.findByTestId("memory-record-sheet");
    fireEvent.keyDown(sheet, { key: "Escape" });
    await act(() => nextRouter.settle());
    expect(nextRouter.url).toBe("/memory/s1?tab=search");
    expect(screen.getByTestId("memory-search-result")).toHaveTextContent("likes tea");
    // The Sheet's close went back: no entry is left that would reopen it.
    expect(nextRouter.entries).toEqual(["/memory/s1?tab=search"]);
  });
});
