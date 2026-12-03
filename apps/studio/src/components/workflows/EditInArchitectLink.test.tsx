import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { EditInArchitectLink } from "./EditInArchitectLink";

let urls: string[];

function stub(status: number, body: unknown) {
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    urls.push(String(url));
    const form = String(url).includes("/architect/workflows/");
    return new Response(JSON.stringify(form ? body : {}), { status: form ? status : 404, headers: { "Content-Type": "application/json" } });
  }));
}

beforeEach(() => {
  urls = [];
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "test-token");
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

const asked = () => waitFor(() => expect(urls.some((u) => u.endsWith("/api/v1/architect/workflows/row-w1"))).toBe(true));
const loaded = { id: "triage", workflow_id: "row-w1", version: 1, revision: 2, archived: false, spec: { name: "Triage", steps: [] } };

describe("EditInArchitectLink", () => {
  it("links a workflow the form can edit to the Architect page with it selected", async () => {
    stub(200, loaded);
    render(<EditInArchitectLink workflowId="row-w1" revision={2} />);
    expect(await screen.findByRole("link", { name: "Edit in Architect" })).toHaveAttribute("href", "/architect?workflow=row-w1");
  });

  it.each([
    ["was not made by the Architect", 404, { detail: "no", code: "not_found" }],
    ["the form cannot write", 422, { detail: "no", code: "not_editable" }],
    ["is archived", 200, { ...loaded, archived: true }],
  ])("offers nothing for a workflow that %s", async (_why, status, body) => {
    stub(status, body);
    const { container } = render(<EditInArchitectLink workflowId="row-w1" revision={2} />);
    await asked();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(container).toBeEmptyDOMElement();
  });
});
