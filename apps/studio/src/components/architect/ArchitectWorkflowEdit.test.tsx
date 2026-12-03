// Editing an Architect-made workflow in the page's Workflow form: from the created list, or from `?workflow=`.
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import React from "react";

let search = "";
vi.mock("next/navigation", () => ({
  usePathname: () => "/architect",
  useParams: () => ({}),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }),
  useSearchParams: () => new URLSearchParams(search),
}));
vi.mock("@/components/agentPage/ChatTab", () => ({ ChatTab: () => <div data-testid="chat-tab" /> }));

import { FrameHarness } from "@/components/frame/frameTesting";
import ArchitectPageRoute from "@/app/architect/page";
import { OPTIONS, SEEDED_STATE, stubArchitectApi } from "./architectFixtures";
import { chooseValue, selectValue } from "@/test/select";

const WORKFLOW_OPTIONS = {
  ...OPTIONS,
  tools: [...OPTIONS.tools, { id: "http.request_unsafe", title: "HTTP request (unsafe)", description: "Any host.", requires_approval: true }],
};

const loaded = (revision = 4, extra: Record<string, unknown> = {}, spec: Record<string, unknown> = {}) => ({
  id: "triage",
  workflow_id: "row-w1",
  version: 1,
  revision,
  archived: false,
  spec: {
    name: "Triage",
    id: "triage",
    description: "Sorts the tickets.",
    input_description: "A ticket.",
    steps: [
      { kind: "agent", id: "sort", agent: "faq-bot", prompt: "Sort {{input}}" },
      { kind: "tool", id: "send", tool: "http.get", params: { url: "{{previous}}" }, on_error: "continue" },
    ],
    ...spec,
  },
  ...extra,
});

const saved = (revision: number) => ({ id: "triage", workflow_id: "row-w1", version: 1, revision, published: false, warnings: [] });

beforeEach(() => {
  search = "";
  window.localStorage.clear();
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "test-token");
  vi.stubGlobal("DOMMatrixReadOnly", class { m22 = 1; });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

function mount(routes: Parameters<typeof stubArchitectApi>[0]) {
  const api = stubArchitectApi({ "GET /architect": SEEDED_STATE, "GET /architect/options": WORKFLOW_OPTIONS, ...routes });
  vi.stubGlobal("fetch", vi.fn(api.fetchMock));
  render(<FrameHarness><ArchitectPageRoute /></FrameHarness>);
  return api;
}

async function click(el: Element) {
  await act(async () => {
    fireEvent.pointerDown(el, { button: 0, ctrlKey: false });
    fireEvent.mouseDown(el, { button: 0, ctrlKey: false });
    fireEvent.pointerUp(el);
    fireEvent.mouseUp(el);
    fireEvent.click(el);
  });
}

async function openTriage() {
  const list = await screen.findByTestId("architect-created");
  await click(within(list).getByRole("button", { name: /Triage/ }));
  await waitFor(() => expect(screen.getByLabelText("Name")).toHaveValue("Triage"));
}

const posts = (api: ReturnType<typeof stubArchitectApi>) =>
  api.calls.filter((c) => c.key === "POST /architect/workflows").map((c) => c.body as Record<string, unknown> & { spec: Record<string, unknown> });

describe("editing a workflow on the Architect page", () => {
  test("clicking a workflow in the list opens the Workflow tab with its draft in the form", async () => {
    mount({ "GET /architect/workflows/row-w1": loaded() });
    await openTriage();
    expect(screen.getByRole("tab", { name: "Workflow" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByLabelText("Id")).toHaveValue("triage");
    expect(screen.getByLabelText("Id")).toHaveAttribute("readonly");
    expect(screen.getByLabelText("What it is given")).toHaveValue("A ticket.");
    expect(screen.getByRole("group", { name: "Step 1 · Agent" })).toBeInTheDocument();
    expect(selectValue(within(screen.getByRole("group", { name: "Step 2 · Tool" })).getByLabelText("Tool"))).toBe("http.get");
    expect(within(screen.getByTestId("architect-created")).getByRole("button", { name: /Triage/ })).toHaveAttribute("aria-current", "true");
  });

  test("changing a step's tool and saving updates that workflow at the revision that was read, then at the new one", async () => {
    let revision = 4;
    const api = mount({
      "GET /architect/workflows/row-w1": loaded(),
      "POST /architect/workflows": () => ({ body: saved((revision += 1)) }),
    });
    await openTriage();
    chooseValue(within(screen.getByRole("group", { name: "Step 2 · Tool" })).getByLabelText("Tool"), "http.request_unsafe");
    await click(screen.getByRole("button", { name: "Save draft" }));
    await screen.findByText("Saved as a draft. Nothing that is running changed.");
    expect(posts(api)[0]).toMatchObject({ publish: false, expected_version: 1, expected_revision: 4 });
    expect(posts(api)[0].spec).toMatchObject({ id: "triage", name: "Triage" });
    expect((posts(api)[0].spec.steps as unknown[])[1]).toEqual({ kind: "tool", id: "send", tool: "http.request_unsafe", params: { url: "{{previous}}" }, on_error: "continue" });
    await click(screen.getByRole("button", { name: "Save draft" }));
    await waitFor(() => expect(posts(api)).toHaveLength(2));
    expect(posts(api)[1]).toMatchObject({ expected_revision: 5 });
  });

  test("what was saved is still in the form after looking at another tab", async () => {
    const api = mount({ "GET /architect/workflows/row-w1": loaded(), "POST /architect/workflows": () => ({ body: saved(5) }) });
    await openTriage();
    await act(async () => {
      fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Triage two" } });
    });
    await click(screen.getByRole("button", { name: "Save draft" }));
    await screen.findByText("Saved as a draft. Nothing that is running changed.");
    await click(screen.getByRole("tab", { name: "Chat" }));
    await click(screen.getByRole("tab", { name: "Workflow" }));
    expect(screen.getByLabelText("Name")).toHaveValue("Triage two");
    await click(screen.getByRole("button", { name: "Save draft" }));
    await waitFor(() => expect(posts(api)).toHaveLength(2));
    expect(posts(api)[1]).toMatchObject({ expected_revision: 5 });
  });

  test("a draft changed elsewhere shows the notice; saving over it sends the current revision", async () => {
    let attempts = 0;
    const api = mount({
      "GET /architect/workflows/row-w1": loaded(),
      "POST /architect/workflows": () =>
        (attempts += 1) === 1
          ? { status: 409, body: { detail: "changed", code: "revision_mismatch", current_revision: 9, latest_version: 1 } }
          : { body: saved(10) },
    });
    await openTriage();
    await click(screen.getByRole("button", { name: "Save draft" }));
    const notice = await screen.findByTestId("workflow-version-conflict");
    expect(notice).toHaveTextContent("draft changed since the form was loaded");
    await click(within(notice).getByRole("button", { name: "Save over it" }));
    await screen.findByText("Saved as a draft. Nothing that is running changed.");
    expect(posts(api)[1]).toMatchObject({ expected_version: 1, expected_revision: 9 });
    expect(screen.queryByTestId("workflow-version-conflict")).not.toBeInTheDocument();
  });

  test("Reload the latest reads the workflow again and replaces the form", async () => {
    let reads = 0;
    mount({
      "GET /architect/workflows/row-w1": () => ({ body: (reads += 1) === 1 ? loaded() : loaded(9, {}, { name: "Triage renamed" }) }),
      "POST /architect/workflows": () => ({ status: 409, body: { detail: "changed", code: "revision_mismatch", current_revision: 9, latest_version: 1 } }),
    });
    await openTriage();
    await click(screen.getByRole("button", { name: "Save draft" }));
    await click(within(await screen.findByTestId("workflow-version-conflict")).getByRole("button", { name: "Reload the latest" }));
    await waitFor(() => expect(screen.getByLabelText("Name")).toHaveValue("Triage renamed"));
    expect(screen.queryByTestId("workflow-version-conflict")).not.toBeInTheDocument();
  });

  test("a workflow's own input and output schemas and a bare tool step's routing are saved back", async () => {
    const input_schema = { type: "object", properties: { ticket: { type: "string" } } };
    const output_schema = { type: "object" };
    const api = mount({
      "GET /architect/workflows/row-w1": loaded(4, {}, {
        input_description: undefined, input_schema, output_schema,
        steps: [{ kind: "tool", id: "send", tool: "http.get", params: {}, next: "end", on_error: "continue" }],
      }),
      "POST /architect/workflows": () => ({ body: saved(5) }),
    });
    await openTriage();
    expect(screen.queryByLabelText("What it is given")).not.toBeInTheDocument();
    expect(JSON.parse((screen.getByLabelText("Input schema") as HTMLTextAreaElement).value)).toEqual(input_schema);
    await act(async () => {
      fireEvent.change(screen.getByLabelText("Input schema"), { target: { value: "not json" } });
    });
    await click(screen.getByRole("button", { name: "Save draft" }));
    expect(await screen.findByText("Input schema: this is not valid JSON.")).toBeInTheDocument();
    expect(posts(api)).toHaveLength(0);
    const changed = { type: "object", properties: { ticket: { type: "integer" } } };
    await act(async () => {
      fireEvent.change(screen.getByLabelText("Input schema"), { target: { value: JSON.stringify(changed) } });
    });
    await click(screen.getByRole("button", { name: "Save draft" }));
    await waitFor(() => expect(posts(api)).toHaveLength(1));
    expect(posts(api)[0].spec).toMatchObject({ input_schema: changed, output_schema });
    expect(posts(api)[0].spec.steps).toEqual([{ kind: "tool", id: "send", tool: "http.get", next: "end", on_error: "continue" }]);
  });

  test("an archived workflow opens read-only", async () => {
    mount({ "GET /architect/workflows/row-w1": loaded(4, { archived: true }) });
    await openTriage();
    expect(screen.getByText(/This workflow is archived/)).toBeInTheDocument();
    expect(screen.getByLabelText("Name")).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Save draft" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save and go live" })).not.toBeInTheDocument();
  });

  test("a draft the form cannot write shows why instead of a form", async () => {
    mount({ "GET /architect/workflows/row-w1": () => ({ status: 422, body: { detail: "not_editable: the draft's step 'sort' pins an agent version", code: "not_editable" } }) });
    const list = await screen.findByTestId("architect-created");
    await click(within(list).getByRole("button", { name: /Triage/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("pins an agent version");
    expect(screen.queryByTestId("workflow-form")).not.toBeInTheDocument();
  });

  test("?workflow= opens that workflow, and New starts an empty one again", async () => {
    search = "workflow=row-w1";
    mount({ "GET /architect/workflows/row-w1": loaded() });
    await waitFor(() => expect(screen.getByLabelText("Name")).toHaveValue("Triage"));
    await act(async () => {
      fireEvent.keyDown(screen.getByTestId("architect-new"), { key: "Enter" });
    });
    await act(async () => {
      fireEvent.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: "Workflow" }));
    });
    await waitFor(() => expect(screen.getByLabelText("Name")).toHaveValue(""));
    expect(screen.getByLabelText("Id")).not.toHaveAttribute("readonly");
  });
});
