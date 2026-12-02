/** `/workflows/templates`: the built-in templates, what each needs, and "Use template" (drafts only). */
import React from "react";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkflowTemplates } from "./WorkflowTemplates";

const items = [
  {
    id: "feed-digest", wave: 1, title: "Feed digest, approved before posting", summary: "Reads a feed and posts a digest.",
    shows: ["schedule", "approval"], secrets: [{ name: "digest-webhook-token", purpose: "The destination's token" }],
    tools: ["http.request"], available: true, missing: [],
  },
  {
    id: "api-health-check", wave: 1, title: "API health check", summary: "Alerts once.", shows: ["branch"], secrets: [],
    tools: ["http.request", "workflow.history"], available: false, missing: ["tool:workflow.history"],
  },
];
const used = {
  template_id: "feed-digest", workflow_id: "wf-9", slug: "feed-digest", name: "Feed digest, approved before posting",
  agents: [{ template_id: "digest-writer", id: "digest-writer", agent_id: "ag-1", name: "Digest writer" }],
  eval_suite_id: "es-1", secrets: items[0].secrets, setup: ["Replace the destination address."],
};

let calls: { url: string; method: string; body: unknown }[];
let useResponse: { status: number; body: unknown };
beforeEach(() => {
  process.env.NEXT_PUBLIC_EAP_DEV_TOKEN = "Bearer test";
  calls = [];
  useResponse = { status: 201, body: used };
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const call = { url: String(url), method: init?.method ?? "GET", body: init?.body ? JSON.parse(String(init.body)) : null };
    calls.push(call);
    const answer = call.method === "POST" ? useResponse : { status: 200, body: { items } };
    return new Response(JSON.stringify(answer.body), { status: answer.status, headers: { "Content-Type": "application/json" } });
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const card = async (title: string) => (await screen.findByRole("heading", { name: title })).closest("li") as HTMLElement;

describe("WorkflowTemplates", () => {
  it("lists each template with what it shows and needs", async () => {
    render(<WorkflowTemplates />);
    const digest = await card("Feed digest, approved before posting");
    expect(digest).toHaveTextContent("Reads a feed and posts a digest.");
    expect(digest).toHaveTextContent("digest-webhook-token");
    expect(digest).toHaveTextContent("approval");
    expect(within(digest).getByRole("button", { name: "Use Feed digest, approved before posting" })).toBeEnabled();
  });

  it("says why a template cannot be used here and offers no use", async () => {
    render(<WorkflowTemplates />);
    const health = await card("API health check");
    expect(health).toHaveTextContent(/workflow\.history/);
    expect(within(health).getByRole("button", { name: "Use API health check" })).toBeDisabled();
  });

  it("uses a template and shows the drafts made and what is left to do", async () => {
    render(<WorkflowTemplates />);
    const digest = await card("Feed digest, approved before posting");
    fireEvent.click(within(digest).getByRole("button", { name: "Use Feed digest, approved before posting" }));
    const result = await within(digest).findByRole("status");
    expect(result).toHaveTextContent("Nothing is live yet");
    expect(within(result).getByRole("link", { name: "Open the workflow draft" })).toHaveAttribute("href", "/workflows/wf-9");
    expect(within(result).getByRole("link", { name: "Digest writer" })).toHaveAttribute("href", expect.stringContaining("/agents/ag-1"));
    expect(result).toHaveTextContent("Replace the destination address.");
    expect(result).toHaveTextContent("digest-webhook-token");
    const post = calls.find((c) => c.method === "POST")!;
    expect(post.url).toContain("/api/v1/workflow-templates/feed-digest/use");
    expect(post.body).toEqual({});
  });

  it("shows a refusal on the card and keeps the button", async () => {
    useResponse = { status: 409, body: { detail: "This platform cannot take the template: it lacks model.", code: "template_unavailable" } };
    render(<WorkflowTemplates />);
    const digest = await card("Feed digest, approved before posting");
    fireEvent.click(within(digest).getByRole("button", { name: "Use Feed digest, approved before posting" }));
    expect(await within(digest).findByRole("alert")).toHaveTextContent("it lacks model");
    expect(within(digest).getByRole("button", { name: "Use Feed digest, approved before posting" })).toBeEnabled();
  });
});
