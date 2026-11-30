import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RunSubscriptions } from "./RunSubscriptions";

const SUB = {
  id: "sub1", conversation_id: "c1", agent_id: "a1", source: { workflow_id: "w1", schedule_id: null },
  workflow_name: "Triage", on: ["completed", "failed"], enabled: true, disabled_reason: null,
  created_by: "user:ann", created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
};

let calls: { method: string; path: string; body?: unknown }[] = [];
let items: unknown[] = [];

const json = (body: unknown, status = 200) =>
  new Response(status === 204 ? null : JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

beforeEach(() => {
  calls = [];
  items = [SUB];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://studio.test");
    const method = init?.method ?? "GET";
    const path = url.pathname.replace(/^.*\/api\/v1/, "");
    calls.push({ method, path: `${path}${url.search}`, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    if (path === "/run-subscriptions" && method === "GET") return json({ items });
    if (path === "/run-subscriptions" && method === "POST") return json({ ...SUB, id: "sub2", conversation_id: "c2", on: ["failed"] }, 201);
    if (path === "/run-subscriptions/sub1" && method === "DELETE") return json(null, 204);
    if (path === "/agents") return json([{ id: "a1", name: "Support bot", latest_version: 1 }]);
    if (path === "/conversations") return json({ items: [{ id: "c1", agent_id: "a1", title: "Home" }, { id: "c2", agent_id: "a1", title: "Reviews" }], next_before: null });
    if (path === "/workflows/w1/schedules") return json({ items: [{ id: "sch1", workflow_id: "w1", name: "Nightly" }], next_before: null });
    return json({ detail: "Not found" }, 404);
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("RunSubscriptions", () => {
  it("lists the workflow's subscriptions with the agent, conversation, statuses and state", async () => {
    items = [SUB, { ...SUB, id: "sub3", conversation_id: "c9", enabled: false, disabled_reason: "agent_archived", source: { workflow_id: "w1", schedule_id: "sch1" } }];
    render(<RunSubscriptions workflowId="w1" />);
    expect(await screen.findAllByText("Support bot")).toHaveLength(2);
    expect(screen.getByText("Home")).toBeInTheDocument();
    expect(screen.getByText("Disabled: agent_archived")).toBeInTheDocument();
    expect(await screen.findByText("Schedule Nightly")).toBeInTheDocument();
    expect(screen.getAllByText("completed, failed")).toHaveLength(2);
    expect(calls.some((c) => c.path.startsWith("/run-subscriptions?workflow_id=w1"))).toBe(true);
  });

  it("creates a subscription for a chosen agent conversation", async () => {
    items = [];
    render(<RunSubscriptions workflowId="w1" />);
    fireEvent.click(await screen.findByRole("button", { name: "New subscription" }));
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByRole("option", { name: "Support bot" });
    fireEvent.change(within(dialog).getByLabelText("Agent"), { target: { value: "a1" } });
    await waitFor(() => expect(within(dialog).getByRole("option", { name: "Reviews" })).toBeInTheDocument());
    fireEvent.change(within(dialog).getByLabelText("Conversation"), { target: { value: "c2" } });
    fireEvent.click(within(dialog).getByLabelText("completed"));
    fireEvent.click(within(dialog).getByRole("button", { name: "Subscribe" }));
    await waitFor(() => expect(calls.find((c) => c.method === "POST")?.body).toEqual({
      conversation_id: "c2", source: { workflow_id: "w1" }, on: ["failed"],
    }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(screen.getByText("Reviews")).toBeInTheDocument();
  });

  it("deletes a subscription after confirmation", async () => {
    render(<RunSubscriptions workflowId="w1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Delete subscription of Home" }));
    fireEvent.click(await screen.findByRole("button", { name: "Delete subscription" }));
    await waitFor(() => expect(calls.some((c) => c.method === "DELETE" && c.path === "/run-subscriptions/sub1")).toBe(true));
    await waitFor(() => expect(screen.queryByText("Home")).not.toBeInTheDocument());
  });
});
