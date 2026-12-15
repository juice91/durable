/** `/workflows/import`: choose a file, read the report, create drafts after attesting the right to use the file. */
import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkflowImport } from "./WorkflowImport";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";

const report = {
  outcome: "partial",
  steps: [],
  open_items: [{ code: "code_node", step_id: "todo_1", source_node_type: "n8n-nodes-base.code" }],
  required_secrets: [{ reference: "secret:import-ab12-1", used_by: ["request_1"], hint: "header api.example.com" }],
  required_connections: [{ kind: "mcp_server", service: "mailbox", used_by: ["agent_1"] }],
  warnings: [{ code: "model_replaced", step_id: "agent_1", source_node_type: "agent", detail: "some-model" }],
  review: ["imported-agent-1"],
};
const preview = {
  source: { format: "n8n", format_version: null, sha256: "ab", file_name: "flow.json" },
  workflows: [{ name: "Synthetic flow", steps: [{ id: "request_1" }, { id: "todo_1" }] }],
  agents: [{ id: "imported-agent-1", name: "Imported agent 1" }],
  suggested: ["Schedule: add a schedule with the cron 0 7 * * *"],
  report,
  secrets: [] as unknown[], emails: [] as unknown[], can_store_secrets: true, session_id: null as string | null,
};
const confirmable = {
  ...preview,
  session_id: "sess-1",
  secrets: [
    { key: "secret:import-ab12-1", name: "get_x_api_key", node: "Get", field: "header X-Api-Key", hint: "header api.example.com", used_by: ["request_1"] },
    { key: "secret:import-ab12-2", name: "crm.key", node: "Send", field: "body password", hint: "body api.example.com", used_by: ["request_2"] },
  ],
  emails: [{ key: "email-1", input: "notify_to", workflow: 0, node: "Send", field: "notifyTo", address: "someone@mail.test" }],
  report: { ...report, email_inputs: [{ key: "email-1", input: "notify_to", workflow: 0, step_id: "request_2", source_node_type: "n8n-nodes-base.httpRequest", has_default: false }] },
};
const created = {
  id: "imp-1", source: preview.source,
  workflows: [{ workflow_id: "wf-9", slug: "synthetic-flow", name: "Synthetic flow" }],
  agents: [{ agent_id: "ag-1", slug: "imported-agent-1", name: "Imported agent 1", source_id: "imported-agent-1" }],
  suggested: preview.suggested, report,
};
const past = {
  items: [{ id: "imp-0", format: "dify", file_name: "older.yml", sha256: "cd", source_url: null, attested_by: "dev",
    workflow_ids: ["wf-1"], agent_ids: [], created_at: "2026-12-01T10:00:00+00:00" }],
};

let calls: { url: string; method: string; body: Record<string, unknown> | null }[];
let previewAnswer: { status: number; body: unknown };
beforeEach(() => {
  process.env.NEXT_PUBLIC_EAP_DEV_TOKEN = "Bearer test";
  calls = [];
  previewAnswer = { status: 200, body: preview };
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const call = { url: String(url), method: init?.method ?? "GET", body: init?.body ? JSON.parse(String(init.body)) : null };
    calls.push(call);
    const answer = call.url.endsWith("/api/v1/secrets") ? { status: 200, body: [{ name: "crm.key", created_at: "a", updated_at: "b" }] }
      : call.url.endsWith("/import-resolution") ? { status: call.method === "GET" ? 200 : 202, body: { workflow_id: "wf-9", open_items: [{ id: "todo:todo_1" }], original: {}, draft: {}, resolution: null } }
      : call.method === "GET" ? { status: 200, body: past }
      : call.url.endsWith("/preview") ? previewAnswer : { status: 201, body: created };
    return new Response(JSON.stringify(answer.body), { status: answer.status, headers: { "Content-Type": "application/json" } });
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function choose(name: string, text: string) {
  const file = new File([text], name);
  if (!("text" in file)) Object.defineProperty(file, "text", { value: async () => text });
  fireEvent.change(screen.getByLabelText("Workflow file"), { target: { files: [file] } });
}
const posts = () => calls.filter((c) => c.method === "POST");

describe("WorkflowImport", () => {
  it("lists past imports", async () => {
    render(<WorkflowImport />);
    expect(await screen.findByText("older.yml")).toBeInTheDocument();
  });

  it("shows the report of a chosen file without creating anything", async () => {
    render(<WorkflowImport />);
    choose("flow.json", '{"nodes": []}');
    const found = await screen.findByRole("region", { name: "Conversion report" });
    expect(found).toHaveTextContent("Synthetic flow");
    expect(found).toHaveTextContent("Partly converted");
    expect(found).toHaveTextContent("todo_1");
    expect(found).toHaveTextContent("n8n-nodes-base.code");
    expect(found).toHaveTextContent("secret:import-ab12-1");
    expect(found).toHaveTextContent("mailbox");
    expect(found).toHaveTextContent("some-model");
    expect(found).toHaveTextContent("0 7 * * *");
    expect(found).toHaveTextContent(/instructions came from the file/i);
    expect(posts()).toHaveLength(1);
    expect(posts()[0].url).toContain("/api/v1/workflow-imports/preview");
    expect(posts()[0].body).toEqual({ content: '{"nodes": []}', file_name: "flow.json" });
  });

  it("says in words what a write that keeps continue on error does not cover", async () => {
    previewAnswer = { status: 200, body: { ...preview, report: { ...report, warnings: [{ code: "lost_write_stops_run", step_id: "request_1", source_node_type: "n8n-nodes-base.httpRequest", detail: null }] } } };
    render(<WorkflowImport />);
    choose("flow.json", "{\"nodes\": []}");
    const shown = await screen.findByRole("region", { name: "Conversion report" });
    expect(shown).toHaveTextContent("request_1: If this write is sent and no clear answer comes back, the run stops for a person to check, even with continue on error.");
    expect(shown).not.toHaveTextContent("lost write stops run");
  });

  it("creates drafts only after the person attests, and links to them", async () => {
    render(<WorkflowImport />);
    choose("flow.json", "{}");
    const create = await screen.findByRole("button", { name: "Create drafts" });
    expect(create).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Where the file came from (optional)"), { target: { value: "https://example.com/f" } });
    fireEvent.click(screen.getByRole("checkbox", { name: /I may use this file/ }));
    expect(create).toBeEnabled();
    fireEvent.click(create);
    const result = await screen.findByRole("status");
    expect(result).toHaveTextContent("Nothing is live yet");
    expect(within(result).getByRole("link", { name: "Synthetic flow" })).toHaveAttribute("href", "/workflows/wf-9");
    expect(within(result).getByRole("link", { name: "Imported agent 1" })).toHaveAttribute("href", expect.stringContaining("/agents/ag-1"));
    expect(posts()[1].body).toEqual({ content: "{}", file_name: "flow.json", attest: true, source: "https://example.com/f" });
    expect(screen.queryByRole("button", { name: "Create drafts" })).not.toBeInTheDocument();
  });

  it("makes the drafts and asks the Architect about their open items", async () => {
    render(<WorkflowImport />);
    choose("flow.json", "{}");
    const ask = await screen.findByRole("button", { name: "Ask the Architect to resolve open items" });
    expect(ask).toBeDisabled(); // like Create drafts, it needs the attestation
    fireEvent.click(screen.getByRole("checkbox", { name: /I may use this file/ }));
    fireEvent.click(ask);
    expect(await screen.findByText(/The Architect is working on/)).toBeInTheDocument();
    expect(posts().map((c) => c.url.replace(/^.*\/api\/v1/, ""))).toEqual([
      "/workflow-imports/preview", "/workflow-imports", "/workflows/wf-9/import-resolution",
    ]);
    expect(posts()[2].body).toEqual({ complete: false });
  });

  it("says why a file is refused and offers no create", async () => {
    previewAnswer = { status: 422, body: { detail: "The file is not valid JSON or YAML.", code: "parse_failed" } };
    render(<WorkflowImport />);
    choose("broken.json", "{");
    expect(await screen.findByRole("alert")).toHaveTextContent("The file is not valid JSON or YAML.");
    expect(screen.queryByRole("button", { name: "Create drafts" })).not.toBeInTheDocument();
  });

  it("refuses a file over 2 MiB without sending it", async () => {
    render(<WorkflowImport />);
    choose("big.json", "x".repeat(2 * 1024 * 1024 + 1));
    expect(await screen.findByRole("alert")).toHaveTextContent("2 MiB");
    await waitFor(() => expect(posts()).toHaveLength(0));
  });

  async function chooseConfirmable() {
    previewAnswer = { status: 200, body: confirmable };
    render(<WorkflowImport />);
    choose("flow.json", "{}");
    return await screen.findByRole("group", { name: "Get: header X-Api-Key" });
  }
  const attestAndCreate = async () => {
    fireEvent.click(screen.getByRole("checkbox", { name: /I may use this file/ }));
    fireEvent.click(screen.getByRole("button", { name: "Create drafts" }));
    await screen.findByRole("status");
    return posts()[posts().length - 1].body!;
  };

  it("lists each secret found with an empty masked input, a suggested name and nothing ticked", async () => {
    const first = await chooseConfirmable();
    const value = within(first).getByLabelText("Value") as HTMLInputElement;
    expect(value.type).toBe("password");
    expect(value.value).toBe("");
    expect(value.placeholder).toMatch(/from the file/);
    expect(within(first).getByLabelText("Secret name")).toHaveValue("get_x_api_key");
    expect(within(first).getByRole("checkbox", { name: "Save as secret" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: /someone@mail\.test.*notify_to/ })).not.toBeChecked();
    expect(screen.getByRole("region", { name: "Conversion report" })).toHaveTextContent("notify_to");
    expect(screen.getByRole("region", { name: "Conversion report" })).not.toHaveTextContent("someone@mail.test");
  });

  it("sends nothing to store when nothing is ticked, and ends the session", async () => {
    await chooseConfirmable();
    expect(await attestAndCreate()).toEqual({ content: "{}", file_name: "flow.json", attest: true, session_id: "sess-1" });
  });

  it("sends only the ticked secrets and the ticked defaults", async () => {
    const first = await chooseConfirmable();
    fireEvent.change(within(first).getByLabelText("Secret name"), { target: { value: "api.key" } });
    fireEvent.click(within(first).getByRole("checkbox", { name: "Save as secret" }));
    fireEvent.click(screen.getByRole("checkbox", { name: /someone@mail\.test/ }));
    expect(await attestAndCreate()).toEqual({
      content: "{}", file_name: "flow.json", attest: true, session_id: "sess-1",
      secrets: [{ key: "secret:import-ab12-1", name: "api.key" }], email_defaults: ["email-1"],
    });
  });

  it("sends a typed value in place of the file's", async () => {
    const first = await chooseConfirmable();
    fireEvent.click(within(first).getByRole("checkbox", { name: "Save as secret" }));
    fireEvent.change(within(first).getByLabelText("Value"), { target: { value: "FAKE-typed" } });
    expect((await attestAndCreate()).secrets).toEqual([{ key: "secret:import-ab12-1", name: "get_x_api_key", value: "FAKE-typed" }]);
  });

  it("refuses a taken name until the person reuses the stored value", async () => {
    await chooseConfirmable();
    const second = screen.getByRole("group", { name: "Send: body password" });
    fireEvent.click(within(second).getByRole("checkbox", { name: "Save as secret" }));
    fireEvent.click(screen.getByRole("checkbox", { name: /I may use this file/ }));
    expect(await within(second).findByText(/already exists/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create drafts" })).toBeDisabled();
    fireEvent.click(within(second).getByRole("checkbox", { name: /Reuse the stored value/ }));
    expect(within(second).getByLabelText("Value")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Create drafts" }));
    await screen.findByRole("status");
    expect(posts()[1].body!.secrets).toEqual([{ key: "secret:import-ab12-2", name: "crm.key", reuse: true }]);
  });

  it("refuses a name that is not a secret name", async () => {
    const first = await chooseConfirmable();
    fireEvent.click(within(first).getByRole("checkbox", { name: "Save as secret" }));
    fireEvent.change(within(first).getByLabelText("Secret name"), { target: { value: "Not A Name" } });
    fireEvent.click(screen.getByRole("checkbox", { name: /I may use this file/ }));
    expect(within(first).getByText(/lowercase letters/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create drafts" })).toBeDisabled();
  });

  it("offers nothing to store to a person who may not store secrets", async () => {
    previewAnswer = { status: 200, body: { ...confirmable, can_store_secrets: false, session_id: null } };
    render(<WorkflowImport />);
    choose("flow.json", "{}");
    expect(await screen.findByText(/cannot store secrets here/)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: "Save as secret" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Value")).not.toBeInTheDocument();
  });

  it("has no accessibility violations while confirming", async () => {
    const first = await chooseConfirmable();
    fireEvent.click(within(first).getByRole("checkbox", { name: "Save as secret" }));
    fireEvent.change(within(first).getByLabelText("Secret name"), { target: { value: "crm.key" } });
    await within(first).findByText(/already exists/);
    await expectNoAxeViolations(document.body);
  }, AXE_TIMEOUT_MS);
});
