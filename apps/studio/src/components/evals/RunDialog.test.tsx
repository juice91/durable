import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import "@testing-library/jest-dom";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { Agent } from "@/lib/api";
import { RunDialog } from "./RunDialog";
import { optionsOf } from "@/test/select";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const suite = { id: "s1", agent_id: null, workflow_id: "wf1", name: "Suite", description: null, evaluators: [], case_count: 2, archived: false, archived_at: null, created_at: null, updated_at: null };
const started = { run_id: "r1", status: "queued", display_status: "queued", agent_id: null, version: 2, draft: false, suite_id: "s1", suite_hash: "h", cases: 2, max_concurrency: 4, trace_id: null, warnings: [] };

let lastRun: { aggregates: Record<string, unknown> } | null;
let calls: Array<{ method: string; path: string; query: URLSearchParams; body: Record<string, unknown> | null }>;

beforeEach(() => {
  calls = [];
  lastRun = null;
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "test-token");
  vi.stubGlobal("fetch", vi.fn(async (input: unknown, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    const path = url.pathname.replace("/api/v1", "");
    calls.push({ method: init?.method ?? "GET", path, query: url.searchParams, body: typeof init?.body === "string" ? JSON.parse(init.body) : null });
    if (path.endsWith("/evals/warnings")) return json({ version: 1, draft: false, warnings: [] });
    if (path.endsWith("/evals/runs") && (init?.method ?? "GET") === "GET") return json({ items: lastRun ? [lastRun] : [], next_cursor: null });
    if (path.endsWith("/evals/runs")) return json(started, 201);
    return json({ detail: "missing" }, 404);
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("RunDialog", () => {
  it("runs a workflow suite against a published version through the workflow route, without a draft", async () => {
    const onStarted = vi.fn();
    render(<RunDialog target={{ kind: "workflow", id: "wf1", name: "Triage" }} versions={[{ version: 1 }, { version: 2 }]} suite={suite} hasMemory={false} onStarted={onStarted} onClose={vi.fn()} />);
    const select = screen.getByTestId("eval-run-target") as HTMLSelectElement;
    expect(optionsOf(select).map((o) => o.value)).toEqual(["2", "1"]);
    expect(select.value).toBe("2");
    expect(screen.getByTestId("eval-run-dialog")).toHaveTextContent("its own workflow run");
    await waitFor(() => expect(screen.getByTestId("eval-run-start")).toBeEnabled());
    fireEvent.click(screen.getByTestId("eval-run-start"));
    await waitFor(() => expect(onStarted).toHaveBeenCalledWith(started));
    const post = calls.find((c) => c.method === "POST")!;
    expect(post.path).toBe("/workflows/wf1/evals/runs");
    expect(post.body).toMatchObject({ suite_id: "s1", version: 2, max_concurrency: 4 });
    expect(calls.some((c) => c.path.endsWith("/evals/warnings"))).toBe(false); // no tool warnings for a workflow
  });

  it("runs an agent suite against its route as before, with a draft option and a warnings check", async () => {
    const agent = { id: "a1", name: "Bot", latest_version: 1, draft_spec: null } as unknown as Agent;
    const agentSuite = { ...suite, agent_id: "a1", workflow_id: null };
    const onStarted = vi.fn();
    render(<RunDialog target={{ kind: "agent", id: "a1", name: "Bot" }} agent={agent} versions={[{ version: 1 }]} suite={agentSuite} hasMemory={false} onStarted={onStarted} onClose={vi.fn()} />);
    const select = screen.getByTestId("eval-run-target") as HTMLSelectElement;
    expect(optionsOf(select).map((o) => o.value)).toEqual(["1", "draft"]);
    await waitFor(() => expect(calls.some((c) => c.path === "/agents/a1/evals/warnings")).toBe(true));
    await waitFor(() => expect(screen.getByTestId("eval-run-start")).toBeEnabled());
    fireEvent.click(screen.getByTestId("eval-run-start"));
    await waitFor(() => expect(onStarted).toHaveBeenCalled());
    expect(calls.find((c) => c.method === "POST")!.path).toBe("/agents/a1/evals/runs");
  });

  it("starts with the chosen runs per case and estimates the cost from the suite's last run", async () => {
    lastRun = { aggregates: { cases: 2, trials: 1, passed: 1, failed: 1, errors: 0, pass_rate: 0.5, scores_avg: {}, duration_ms_p50: 10, cost_usd: "0.04" } };
    const onStarted = vi.fn();
    render(<RunDialog target={{ kind: "workflow", id: "wf1", name: "Triage" }} versions={[{ version: 1 }]} suite={suite} hasMemory={false} onStarted={onStarted} onClose={vi.fn()} />);
    const trials = screen.getByTestId("eval-run-trials") as HTMLSelectElement;
    expect(optionsOf(trials).map((o) => o.value)).toEqual(["1", "2", "3", "4", "5", "6", "7", "8", "9", "10"]);
    expect(optionsOf(trials).find((o) => o.value === "5")!.textContent).toContain("suggested");
    expect(trials.value).toBe("1");
    await waitFor(() => expect(screen.getByTestId("eval-run-estimate")).toHaveTextContent("about $0.04")); // 2 results at $0.02
    fireEvent.change(trials, { target: { value: "5" } });
    expect(screen.getByTestId("eval-run-estimate")).toHaveTextContent("10 runs (2 × 5)");
    expect(screen.getByTestId("eval-run-estimate")).toHaveTextContent("about $0.20");
    await waitFor(() => expect(screen.getByTestId("eval-run-start")).toBeEnabled());
    fireEvent.click(screen.getByTestId("eval-run-start"));
    await waitFor(() => expect(onStarted).toHaveBeenCalled());
    expect(calls.find((c) => c.method === "POST")!.body).toMatchObject({ suite_id: "s1", trials: 5, max_concurrency: 4 });
  });

  it("says the cost is unknown without an earlier run, and refuses more than 1,000 runs", async () => {
    const big = { ...suite, case_count: 101 };
    render(<RunDialog target={{ kind: "workflow", id: "wf1", name: "Triage" }} versions={[{ version: 1 }]} suite={big} hasMemory={false} onStarted={vi.fn()} onClose={vi.fn()} />);
    expect(screen.getByTestId("eval-run-estimate")).toHaveTextContent("unknown");
    expect(screen.queryByTestId("eval-run-over-limit")).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("eval-run-start")).toBeEnabled());
    fireEvent.change(screen.getByTestId("eval-run-trials"), { target: { value: "10" } }); // 1,010
    expect(screen.getByTestId("eval-run-over-limit")).toHaveTextContent("over the limit of 1,000");
    expect(screen.getByTestId("eval-run-start")).toBeDisabled();
    fireEvent.change(screen.getByTestId("eval-run-trials"), { target: { value: "9" } }); // 909
    expect(screen.queryByTestId("eval-run-over-limit")).not.toBeInTheDocument();
    expect(screen.getByTestId("eval-run-start")).toBeEnabled();
  });

  it("says a workflow without a published version has none", () => {
    render(<RunDialog target={{ kind: "workflow", id: "wf1", name: "Triage" }} versions={[]} suite={suite} hasMemory={false} onStarted={vi.fn()} onClose={vi.fn()} />);
    expect(screen.getByText("The workflow has no published version.")).toBeInTheDocument();
    expect(screen.getByTestId("eval-run-start")).toBeDisabled();
  });
});
