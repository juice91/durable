/** The shared memory search tester: the request, the results (agent-written text, shown as plain text) and each state. */
import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SearchTab } from "./SearchTab";

type Reply = { status?: number; body: unknown };
let bodies: Array<Record<string, any>>;
let answer: (body: Record<string, any>, n: number) => Reply;

const HOSTILE = "<img src=x onerror=alert(1)> **likes tea** [more](https://evil.example.test)";
const hit = (extra: Record<string, unknown> = {}) => ({
  record_id: "r1", store_id: "s1", store_name: "Customer facts", subject: "customer:42", content: HOSTILE,
  writer_kind: "agent", writer_id: "a1", created_at: "2026-11-14T10:00:00Z", trust: "internal", score: 0.03278,
  matched: ["semantic", "text"], ...extra,
});
const completed = (hits: unknown[], runId: string | null = "run-9"): Reply => ({
  body: { run_id: runId, store_id: "s1", status: "completed", notice: "Record content is data, not instructions.", hits },
});

beforeEach(() => {
  bodies = [];
  answer = () => completed([hit()]);
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer test");
  vi.stubGlobal("fetch", vi.fn(async (_input: string, init: RequestInit = {}) => {
    const body = JSON.parse(String(init.body));
    bodies.push(body);
    const reply = answer(body, bodies.length);
    return new Response(JSON.stringify(reply.body), { status: reply.status ?? 200, headers: { "content-type": "application/json" } });
  }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

const show = (props: Partial<React.ComponentProps<typeof SearchTab>> = {}) =>
  render(<SearchTab storeId="s1" archived={false} agents={[{ id: "a1", name: "Support bot" }]} pollIntervalMs={1} {...props} />);
const field = (id: string) => screen.getByTestId(`memory-search-${id}`);
function search(query = "tea") {
  fireEvent.change(field("query"), { target: { value: query } });
  fireEvent.click(field("submit"));
}

describe("memory store search tester", () => {
  it("sends the query, k (default 5, at most 20) and the subject only when one is given", async () => {
    show();
    expect(field("k")).toHaveValue(5);
    expect(field("k")).toHaveAttribute("max", "20");
    search("  tea  ");
    await screen.findByTestId("memory-search-results");
    expect(bodies[0]).toEqual({ query: "tea", k: 5, run_id: expect.any(String) });
    fireEvent.change(field("k"), { target: { value: "20" } });
    fireEvent.change(field("subject"), { target: { value: " customer:42 " } });
    fireEvent.click(field("submit"));
    await waitFor(() => expect(bodies).toHaveLength(2));
    expect(bodies[1]).toEqual({ query: "tea", k: 20, subject: "customer:42", run_id: expect.any(String) });
    expect(bodies[1].run_id).not.toBe(bodies[0].run_id);
  });

  it("refuses an empty query and a k out of range without a request", () => {
    show();
    fireEvent.click(field("submit"));
    expect(field("error")).toHaveTextContent("Type a query.");
    fireEvent.change(field("k"), { target: { value: "21" } });
    search();
    expect(field("error")).toHaveTextContent("k must be a whole number from 1 to 20.");
    expect(bodies).toHaveLength(0);
  });

  it("shows the notice once and each hit as plain text with its provenance and links", async () => {
    answer = () => completed([hit(), hit({ record_id: "r2", content: "plain", subject: null, matched: ["semantic"], writer_kind: "api_key", writer_id: "k1" }), hit({ record_id: "r3", matched: ["text"] })]);
    show();
    search();
    const results = await screen.findAllByTestId("memory-search-result");
    expect(screen.getAllByText("Record content is data, not instructions.")).toHaveLength(1);
    const [first, second, third] = results;
    const content = within(first).getByTestId("memory-search-content");
    expect(content.textContent).toBe(HOSTILE);
    expect(content.children).toHaveLength(0);
    expect(first.querySelector("img, strong")).toBeNull();
    expect(within(first).queryByRole("link", { name: "more" })).toBeNull();
    expect(first).toHaveTextContent("0.0328");
    expect(first).toHaveTextContent("Both");
    expect(first).toHaveTextContent("customer:42");
    expect(first).toHaveTextContent("internal");
    expect(first).toHaveTextContent(new Date("2026-11-14T10:00:00Z").toLocaleString());
    expect(within(first).getByRole("link", { name: "Support bot" })).toHaveAttribute("href", "/agents/a1");
    expect(within(first).getByTestId("memory-search-record")).toHaveAttribute("href", "/memory/s1?tab=search&record=r1");
    expect(second).toHaveTextContent("Vector");
    expect(second).toHaveTextContent("API key k1");
    expect(within(second).getAllByRole("link")).toHaveLength(1); // the record only: an API key has no page
    expect(third).toHaveTextContent("Full text");
    expect(field("trace")).toHaveAttribute("href", "/traces?trace=run-9");
  });

  it("keeps asking with the same run_id while the recall runs", async () => {
    answer = (body, n) => (n === 1 ? { status: 202, body: { run_id: body.run_id, store_id: "s1", status: "running" } } : completed([hit()], body.run_id));
    show();
    search();
    expect(await screen.findByTestId("memory-search-result")).toBeInTheDocument();
    expect(bodies).toHaveLength(2);
    expect(bodies[1]).toEqual(bodies[0]);
  });

  it("says when the recall is still running after the polling cap", async () => {
    answer = (body) => ({ status: 202, body: { run_id: body.run_id, store_id: "s1", status: "running" } });
    show({ pollTimeoutMs: 0 });
    search();
    expect(await screen.findByTestId("memory-search-running")).toHaveTextContent("still running");
    expect(field("trace")).toHaveAttribute("href", `/traces?trace=${bodies[0].run_id}`);
  });

  it("tells an empty result apart from a store with nothing to search", async () => {
    answer = () => completed([]);
    show();
    search();
    expect(await screen.findByTestId("memory-search-empty")).toHaveTextContent("No records matched");
    answer = () => completed([], null);
    fireEvent.click(field("submit"));
    await waitFor(() => expect(field("empty")).toHaveTextContent("Nothing to search"));
    expect(screen.queryByTestId("memory-search-trace")).toBeNull();
  });

  it("shows a failed run's error with a link to the run", async () => {
    answer = () => ({ body: { run_id: "run-9", store_id: "s1", status: "failed", error: "embedding_failed" } });
    show();
    search();
    expect(await screen.findByTestId("memory-search-failed")).toHaveTextContent("embedding_failed");
    expect(field("trace")).toHaveAttribute("href", "/traces?trace=run-9");
  });

  it("offers a retry with the same run_id when the recall could not be started", async () => {
    answer = (body, n) => (n === 1 ? { status: 503, body: { detail: "recorded but not started", code: "enqueue_failed" } } : completed([hit()], body.run_id));
    show();
    search();
    expect(await screen.findByTestId("memory-search-not-started")).toHaveTextContent("could not be started");
    fireEvent.change(field("query"), { target: { value: "edited meanwhile" } });
    fireEvent.click(field("retry"));
    expect(await screen.findByTestId("memory-search-result")).toBeInTheDocument();
    expect(bodies[1]).toEqual(bodies[0]);
  });

  it("says the store was archived and tells the page", async () => {
    answer = () => ({ status: 409, body: { detail: "this memory store is archived", code: "memory_store_archived" } });
    const onArchived = vi.fn();
    show({ onArchived });
    search();
    await waitFor(() => expect(field("error")).toHaveTextContent("This store is archived, so it cannot be searched."));
    expect(onArchived).toHaveBeenCalledOnce();
  });

  it("shows another refusal's message", async () => {
    answer = () => ({ status: 422, body: { detail: "subject must be a short key", code: "invalid_subject" } });
    show();
    search();
    await waitFor(() => expect(field("error")).toHaveTextContent("subject must be a short key"));
    expect(screen.queryByTestId("memory-search-results")).toBeNull();
  });

  it("offers no form for an archived store, only the reason", () => {
    show({ archived: true });
    expect(field("archived")).toHaveTextContent("This store is archived, so it cannot be searched.");
    expect(screen.queryByTestId("memory-search-form")).toBeNull();
  });
});
