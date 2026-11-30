import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import "@testing-library/jest-dom";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import { AttachedScorers } from "@/components/agentPage/AttachedScorers";
import { ScoreTraceDialog } from "@/components/traces/ScoreTraceDialog";
import { TraceScores } from "@/components/traces/TraceScores";
import { BREAKDOWN_OPERATIONS, operationLabel } from "@/lib/metrics";
import { describeEvaluator, evaluatorFromForm } from "@/lib/scorers";
import { ReusableScorers } from "./ReusableScorers";

vi.mock("next/navigation", () => ({
  usePathname: () => "/scorers",
  useParams: () => ({}),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

const T = "2026-11-27T10:00:00Z";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const evaluator = { kind: "llm_judge", rubric: "Polite.", model: { provider: "test", name: "judge" }, include_input: true, max_tokens: 256 } as const;
const judge = { id: "j1", name: "tone", description: null, evaluator, agent_ids: [], created_at: T, updated_at: T };
const budget = { daily_call_limit: 500, daily_cost_limit_usd: "2.50", calls_today: 12, cost_today_usd: "0.04", resets_at: "2026-11-28T00:00:00+00:00" };
const scoreEvent = (seq: number, data: Record<string, unknown>) => ({ seq, ts: T, type: "score", data });

let calls: { method: string; path: string; body: unknown }[];
let store: { scorers: unknown[]; attached: unknown[]; events: unknown[] };

beforeEach(() => {
  calls = [];
  store = { scorers: [judge], attached: [], events: [] };
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "test-token");
  vi.stubGlobal("fetch", vi.fn(async (input: unknown, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    const path = url.pathname.replace("/api/v1", "");
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : null;
    calls.push({ method, path, body });
    if (path === "/scorers" && method === "GET") return json({ items: store.scorers });
    if (path === "/scorers" && method === "POST") return json({ ...judge, id: "j2", name: body.name, evaluator: body.evaluator }, 201);
    if (path === "/scorers/judge-budget") return json(budget);
    if (path === "/agents/a1/scorers" && method === "GET") return json({ items: store.attached });
    if (path === "/agents/a1/scorers/j1" && method === "PUT") {
      store.attached = [{ id: "j1", name: "tone", evaluator, sampling_rate: body.sampling_rate }];
      return json({ items: store.attached });
    }
    if (path === "/models") return json({ items: [{ id: "test:judge", provider: "test", name: "judge", wildcard: false }] });
    if (path === "/providers") return json({ items: [] });
    if (path === "/runs/r1/events") return json(store.events);
    return json({ detail: "missing" }, 404);
  }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

describe("an LLM judge as a reusable scorer", () => {
  it("builds the evaluator from the form and describes it", () => {
    expect(evaluatorFromForm("llm_judge", "Polite.", "", {}, { model: "test:judge", maxTokens: "256", includeInput: true, passThreshold: "" })).toEqual(evaluator);
    expect(evaluatorFromForm("llm_judge", " ", "", {}, { model: "test:judge", maxTokens: "256", includeInput: true, passThreshold: "" })).toBe("Enter a rubric.");
    expect(evaluatorFromForm("llm_judge", "x", "", {}, { model: "", maxTokens: "256", includeInput: true, passThreshold: "" })).toBe("Choose a judge model.");
    expect(evaluatorFromForm("llm_judge", "x", "", {}, { model: "test:judge", maxTokens: "12", includeInput: true, passThreshold: "" })).toMatch(/64 to 4096/);
    expect(evaluatorFromForm("llm_judge", "x", "", {}, { model: "test:judge", maxTokens: "256", includeInput: false, passThreshold: "2" })).toMatch(/between 0 and 1/);
    expect(describeEvaluator(evaluator)).toBe("judged by test:judge, at most 256 answer tokens");
  });

  it("has a model, a token limit and a rubric in the new scorer form", async () => {
    const { container } = render(<ReusableScorers />);
    await screen.findByTestId("reusable-scorer");
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "helpful" } });
    fireEvent.change(screen.getByLabelText("Check"), { target: { value: "llm_judge" } });
    fireEvent.change(screen.getByLabelText("Rubric"), { target: { value: "Helpful." } });
    // The picker swaps its controls once the model list is in.
    await waitFor(() => expect(screen.getByLabelText("Judge provider")).toBeInTheDocument());
    expect(screen.getByLabelText("Max answer tokens")).toHaveValue("512");
    expect(screen.getByLabelText("Show the judge the input")).toBeChecked();
    await waitFor(() => expect(screen.getByTestId("reusable-scorers")).toHaveTextContent("12 of 500 judge calls used today"));
    await expectNoAxeViolations(container);
  }, AXE_TIMEOUT_MS);

  it("shows the model, the sampling rate and the daily cap when attached", async () => {
    render(<AttachedScorers agentId="a1" />);
    await screen.findByText("No scorers attached.");
    fireEvent.change(screen.getByLabelText("Scorer"), { target: { value: "j1" } });
    // Before attaching: what it will use.
    const notice = await screen.findByTestId("judge-budget");
    expect(notice).toHaveTextContent("12 of 500 judge calls used today");
    expect(notice).toHaveTextContent("$0.04 of $2.50");
    fireEvent.change(screen.getByLabelText("Sample %"), { target: { value: "10" } });
    fireEvent.click(screen.getByRole("button", { name: "Attach" }));
    const row = await screen.findByTestId("attached-scorer");
    expect(row).toHaveTextContent("judged by test:judge, at most 256 answer tokens, 10% of runs");
    expect(screen.getByTestId("judge-budget")).toHaveTextContent("500");
    expect(calls.find((c) => c.method === "PUT")?.body).toEqual({ sampling_rate: 0.1 });
  });
});

describe("judge scores of a run", () => {
  const deterministic = scoreEvent(5, { scorer: "digits", scorer_id: "s1", score: 1, passed: true, reason: null });
  const judged = scoreEvent(7, { scorer: "tone", scorer_id: "j1", score: 0.9, passed: true, reason: null, model_id: "test:judge", cost_usd: "0.0012" });
  const skipped = scoreEvent(6, { scorer: "tone", scorer_id: "j1", score: null, passed: false, skipped: true, reason: "skipped: the daily limit of judge calls or judge cost was reached" });

  it("shows judge scores next to deterministic ones, with the judge's model and cost", async () => {
    store.events = [deterministic, judged];
    render(<TraceScores runId="r1" />);
    const rows = await screen.findAllByTestId("trace-score");
    expect(rows).toHaveLength(2);
    expect(rows[1]).toHaveTextContent("test:judge");
    expect(rows[1]).toHaveTextContent("$0.0012");
  });

  it("marks a skipped judge, and hides the skip once the run is judged", async () => {
    store.events = [skipped];
    render(<TraceScores runId="r1" />);
    const row = await screen.findByTestId("trace-score");
    expect(within(row).getByText("Skipped")).toBeInTheDocument();
    expect(row).toHaveTextContent("daily limit");
    expect(within(row).queryByText("Failed")).not.toBeInTheDocument();
    cleanup();
    store.events = [skipped, judged];
    render(<TraceScores runId="r1" />);
    const rows = await screen.findAllByTestId("trace-score");
    expect(rows).toHaveLength(1);
    expect(within(rows[0]).getByText("Passed")).toBeInTheDocument();
  });

  it("lets a skipped judge be requested again", async () => {
    store.events = [skipped];
    render(<ScoreTraceDialog runId="r1" agentId={null} open onOpenChange={() => {}} onRequested={() => {}} />);
    const box = await screen.findByRole("checkbox");
    expect(box).not.toBeDisabled();
    expect(box).not.toBeChecked();
  });
});

describe("scoring cost in metrics", () => {
  it("is its own operation", () => {
    expect(BREAKDOWN_OPERATIONS).toContain("scoring");
    expect(operationLabel("scoring")).toBe("Live scoring");
  });
});
