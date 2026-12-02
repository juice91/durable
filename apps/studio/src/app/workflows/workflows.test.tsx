import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { demoSpec } from "@/test/workflowFixtures";
import { routes } from "@/lib/routes";

const push = vi.fn();
// SL.14: the detail page reads its tab (`?tab=runs`) and hosts the trace Sheet, so it also needs
// the search parameters, the pathname and router.replace.
vi.mock("next/navigation", () => ({
  useParams: () => ({ id: "wf-1" }),
  useRouter: () => ({ push, replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/workflows/wf-1",
}));
vi.mock("next/link", () => ({ default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => <a href={href} {...rest}>{children}</a> }));

import WorkflowsPage from "./page";
import WorkflowDetailPage from "./[id]/page";
import { workflowRunLedger } from "@/lib/workflows";

const fetchMock = vi.fn();
const json = (status: number, body: unknown) => Promise.resolve(new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));

const WF = { id: "wf-1", name: "Triage", draft_spec: demoSpec, latest_version: 2 };
const V2 = { workflow_id: "wf-1", version: 2, spec: demoSpec, spec_hash: "h2", created_at: "2026-11-13T09:00:00Z", created_by: "dev" };
const V1 = { ...V2, version: 1, spec: { ...demoSpec, steps: demoSpec.steps.slice(0, 1).map((s) => ({ ...s, next: null })) }, spec_hash: "h1" };

let runResponses: Array<() => Promise<Response>> = [];
let explanation: (() => Promise<Response>) | null = null;
const EXPLAIN = { workflow_id: "wf-1", version: 2, locale: "zh-TW", model: "test:echo", created_at: "2026-11-20T10:00:00Z", summary: "先判斷是否緊急，再決定要不要通知。", inputs: [], outcomes: [], steps: [{ id: "route", note: "判斷這次是否緊急。" }] };

function route(url: string, init?: RequestInit): Promise<Response> {
  const u = new URL(url);
  if (u.pathname === "/api/v1/workflows") return json(200, [WF, { id: "wf-2", name: "Draft", draft_spec: demoSpec, latest_version: null }]);
  if (u.pathname === "/api/v1/workflows/wf-1") return json(200, WF);
  if (u.pathname === "/api/v1/workflows/wf-1/versions") return json(200, [V2, V1]);
  if (u.pathname === "/api/v1/workflows/wf-1/versions/2") return json(200, V2);
  if (u.pathname === "/api/v1/runs") return json(200, { items: [{ run_id: "aaaaaaaa-1", kind: "workflow", workflow_id: "wf-1", workflow_version: 2, display_status: "completed", status: "completed", created_at: "2026-11-13T10:00:00Z", updated_at: "2026-11-13T10:00:02.500Z" }], next_before: null });
  if (u.pathname === "/api/v1/workflows/wf-1/explanation") {
    if (init?.method === "POST") return json(200, EXPLAIN);
    return explanation ? explanation() : json(404, { detail: "none", code: "explanation_missing" });
  }
  if (u.pathname === "/api/v1/workflows/wf-1/runs" && init?.method === "POST") return runResponses.shift()!();
  return json(404, { detail: "not mocked" });
}

beforeAll(() => {
  class RO { observe() {} unobserve() {} disconnect() {} }
  vi.stubGlobal("ResizeObserver", RO);
  vi.stubGlobal("DOMMatrixReadOnly", class { m22 = 1; });
});

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer test");
  fetchMock.mockReset();
  fetchMock.mockImplementation(route);
  vi.stubGlobal("fetch", fetchMock);
  push.mockReset();
  workflowRunLedger.reset();
  runResponses = [];
  explanation = null;
  vi.stubGlobal("navigator", { ...navigator, language: "zh-TW" });
});

afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
});

describe("/workflows", () => {
  it("lists name, step count and a schedules link, and leaves idle counts blank", async () => {
    render(<WorkflowsPage />);
    const row = await screen.findByTestId("workflow-row-wf-1");
    expect(within(row).getByRole("link", { name: "Triage" })).toHaveAttribute("href", routes.workflow("wf-1"));
    await waitFor(() => expect(row).toHaveTextContent("5"));
    expect(row).not.toHaveTextContent("Draft only");
    expect(screen.getByTestId("workflow-row-wf-2")).toHaveTextContent("5");
    expect(screen.getByTestId("workflows-schedules")).toHaveAttribute("href", routes.workflowSchedules());
  });

  it("says an empty list can be filled by the Architect (linked) or the API", async () => {
    fetchMock.mockImplementation((url: string) => json(200, new URL(url).pathname === "/api/v1/workflows" ? [] : {}));
    render(<WorkflowsPage />);
    const empty = await screen.findByTestId("datalist-empty");
    expect(within(empty).getByRole("link", { name: "Architect" })).toHaveAttribute("href", routes.architect());
    expect(empty).toHaveTextContent("POST /api/v1/workflows");
    expect(empty).toHaveTextContent("Publish a version to run it here.");
  });
});

describe("/workflows/[id]", () => {
  async function renderDetail() {
    render(<WorkflowDetailPage />);
    await screen.findByTestId("workflow-graph");
  }

  it("renders the published graph, switches versions and shows run history", async () => {
    await renderDetail();
    expect(screen.getByTestId("workflow-step-route")).toHaveTextContent("input.urgent eq true");
    expect(screen.getByTestId("workflow-node-route")).toHaveAttribute("data-step-type", "branch");
    fireEvent.change(screen.getByLabelText("Version"), { target: { value: "1" } });
    await waitFor(() => expect(screen.queryByTestId("workflow-step-route")).toBeNull());
    const row = await screen.findByTestId("workflow-run-row-aaaaaaaa-1");
    expect(within(row).getByRole("link")).toHaveAttribute("href", routes.workflowRun("wf-1", "aaaaaaaa-1"));
    expect(row).toHaveTextContent("2.50 s");
  });

  it("points an unpublished workflow at the Publish button, not at the API", async () => {
    fetchMock.mockImplementation((url: string, init?: RequestInit) => {
      const path = new URL(url).pathname;
      if (path === "/api/v1/workflows/wf-1") return json(200, { ...WF, latest_version: null });
      if (path === "/api/v1/workflows/wf-1/versions") return json(200, []);
      return route(url, init);
    });
    render(<WorkflowDetailPage />);
    const publish = await screen.findByTestId("workflow-publish");
    expect(publish).toHaveTextContent("Publish v1");
    const note = screen.getByTestId("workflow-unpublished-note");
    expect(note).toHaveTextContent("No published version: showing the draft.");
    expect(note).toHaveTextContent("To run it, use Publish v1 at the top of the page.");
    expect(document.body.textContent).not.toContain("/api/v1/workflows/");
  });

  it("opens Step details on the right for the LAST step, outside the left panel, and keeps it on re-select", async () => {
    await renderDetail();
    const last = demoSpec.steps[demoSpec.steps.length - 1].id;
    const first = demoSpec.steps[0].id;
    expect(screen.queryByTestId("workflow-step-details")).toBeNull();
    fireEvent.click(within(screen.getByTestId(`workflow-step-${last}`)).getAllByRole("button")[0]);
    const details = await screen.findByTestId("workflow-step-details");
    expect(screen.getByTestId("workflow-panel").contains(details)).toBe(false);
    expect(screen.getByTestId("workflow-panel-body").contains(details)).toBe(false);
    expect(details.className).toContain("right-4");
    expect(within(details).getByTestId("step-definition")).toHaveTextContent(last);
    // the same step again does not toggle it off
    fireEvent.click(within(screen.getByTestId(`workflow-step-${last}`)).getAllByRole("button")[0]);
    expect(screen.getByTestId("workflow-step-details")).toBeInTheDocument();
    // another step swaps the content
    fireEvent.click(within(screen.getByTestId(`workflow-step-${first}`)).getAllByRole("button")[0]);
    expect(within(screen.getByTestId("workflow-step-details")).getByTestId("step-definition")).toHaveTextContent(first);
    fireEvent.click(screen.getByTestId("step-definition-close"));
    expect(screen.queryByTestId("workflow-step-details")).toBeNull();
  });

  it("opens Step details from a canvas node click and closes on Escape", async () => {
    await renderDetail();
    fireEvent.click(screen.getByTestId("workflow-node-route"));
    expect(await screen.findByTestId("workflow-step-details")).toBeInTheDocument();
    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("workflow-step-details")).toBeNull());
  });

  it("shows no AI note in the step list; the note appears only in Step details", async () => {
    explanation = () => json(200, EXPLAIN);
    await renderDetail();
    expect(screen.queryByTestId("workflow-step-ai-note-route")).toBeNull();
    expect(within(screen.getByTestId("workflow-step-list")).queryByText("判斷這次是否緊急。")).toBeNull();
    fireEvent.click(within(screen.getByTestId("workflow-step-route")).getAllByRole("button")[0]);
    const details = await screen.findByTestId("workflow-step-details");
    expect(await within(details).findByTestId("step-explanation-note")).toHaveTextContent("判斷這次是否緊急。");
  });

  it("offers Generate explanation in Step details when missing: one POST on click, never on load", async () => {
    await renderDetail();
    fireEvent.click(within(screen.getByTestId("workflow-step-route")).getAllByRole("button")[0]);
    const details = await screen.findByTestId("workflow-step-details");
    const generate = await within(details).findByTestId("step-explanation-generate");
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST" && String(init?.body).includes("refresh"))).toBe(false);
    fireEvent.click(generate);
    expect(await within(details).findByTestId("step-explanation-note")).toHaveTextContent("判斷這次是否緊急。");
    const post = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST" && String(init?.body).includes("refresh"));
    expect(post).toHaveLength(1);
    expect(JSON.parse(post[0][1].body)).toEqual({ version: 2, locale: "zh-TW", refresh: false });
  });

  it("maps 422 field errors onto the form", async () => {
    await renderDetail();
    runResponses.push(() => json(422, { detail: [{ loc: ["body", "input", "text"], msg: "does not satisfy the input schema's 'required' keyword", type: "json_schema.required" }] }));
    fireEvent.click(screen.getByRole("button", { name: "Run workflow" }));
    expect(await screen.findByTestId("field-error-text")).toHaveTextContent("required");
    expect(push).not.toHaveBeenCalled();
  });

  it("reuses the run id after a lost response, never retries by itself, and opens the run once accepted", async () => {
    await renderDetail();
    fireEvent.change(screen.getByLabelText("Text *"), { target: { value: "hello" } });
    runResponses.push(() => Promise.reject(new TypeError("Failed to fetch")));
    fireEvent.click(screen.getByRole("button", { name: "Run workflow" }));
    expect(await screen.findByTestId("workflow-run-banner")).toHaveTextContent("reuse the same run id");
    expect(screen.getByTestId("workflow-run-reuse-hint")).toHaveAttribute("data-state", "uncertain");
    const posts = () => fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(posts()).toHaveLength(1);
    const firstId = JSON.parse(posts()[0][1].body).run_id;

    runResponses.push(() => json(202, { run_id: firstId, kind: "workflow", workflow_id: "wf-1", version: 2, status: "queued", display_status: "queued", trace_id: null }));
    fireEvent.click(screen.getByRole("button", { name: "Run workflow" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith(routes.workflowRun("wf-1", firstId)));
    const body = JSON.parse(posts()[1][1].body);
    expect(body).toEqual({ input: { text: "hello" }, version: 2, run_id: firstId });
  });
});
