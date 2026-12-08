/** `recallMemoryStore`: the request, following a 202 with the same `run_id`, and how each answer is told apart. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DEFAULT_SHARED_RECALL_K, MAX_SHARED_RECALL_K, recallMemoryStore } from "./memoryStores";

type Call = { url: URL; init: RequestInit; body: Record<string, unknown> };
let calls: Call[];
let answer: (call: Call, n: number) => Response;

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const done = (runId: string | null) => json({ run_id: runId, store_id: "s1", status: "completed", notice: "data only", hits: [] });
const UUID4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

beforeEach(() => {
  calls = [];
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer test");
  vi.stubGlobal("fetch", vi.fn(async (input: string, init: RequestInit = {}) => {
    const call = { url: new URL(input), init, body: JSON.parse(String(init.body)) };
    calls.push(call);
    return answer(call, calls.length);
  }));
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("recallMemoryStore", () => {
  it("mirrors the API's recall limits (eap_schemas.memory)", () => {
    expect([DEFAULT_SHARED_RECALL_K, MAX_SHARED_RECALL_K]).toEqual([5, 20]);
  });

  it("POSTs query, k, subject and a version 4 run_id of its own, and returns a completed answer at once", async () => {
    answer = (call) => done(String(call.body.run_id));
    const outcome = await recallMemoryStore("s/1", { query: "tea", k: 3, subject: "customer:42" });
    expect(calls).toHaveLength(1);
    expect(calls[0].url.pathname).toBe("/api/v1/memory-stores/s%2F1/recall");
    expect(calls[0].url.search).toBe("");
    expect(calls[0].init.method).toBe("POST");
    expect(calls[0].body).toEqual({ query: "tea", k: 3, subject: "customer:42", run_id: expect.stringMatching(UUID4) });
    expect(outcome).toEqual({ status: "completed", runId: calls[0].body.run_id, notice: "data only", hits: [] });
  });

  it("after a 202 sends the same request again, run_id included, until it completes", async () => {
    answer = (call, n) => (n < 3 ? json({ run_id: call.body.run_id, store_id: "s1", status: n === 1 ? "running" : "queued" }, 202) : done(String(call.body.run_id)));
    const outcome = await recallMemoryStore("s1", { query: "tea", k: 5 }, { pollIntervalMs: 1 });
    expect(outcome).toMatchObject({ status: "completed", runId: calls[0].body.run_id });
    expect(calls).toHaveLength(3);
    expect(calls[1].body).toEqual(calls[0].body);
    expect(calls[2].body).toEqual(calls[0].body);
    // A follow-up never asks the API to wait past the polling cap.
    expect(Number(calls[1].url.searchParams.get("wait"))).toBeLessThanOrEqual(15);
  });

  it("gives up after the polling cap and names the run", async () => {
    answer = (call) => json({ run_id: call.body.run_id, store_id: "s1", status: "running" }, 202);
    const outcome = await recallMemoryStore("s1", { query: "tea", k: 5 }, { pollIntervalMs: 1, pollTimeoutMs: 0 });
    expect(outcome).toEqual({ status: "running", runId: calls[0].body.run_id });
    expect(calls).toHaveLength(1);
  });

  it("a store with nothing to match answers a null run", async () => {
    answer = () => done(null);
    expect(await recallMemoryStore("s1", { query: "tea", k: 5 })).toMatchObject({ status: "completed", runId: null });
  });

  it("a failed run carries its error", async () => {
    answer = () => json({ run_id: "r1", store_id: "s1", status: "failed", error: "embedding_failed" });
    expect(await recallMemoryStore("s1", { query: "tea", k: 5 })).toEqual({ status: "failed", runId: "r1", error: "embedding_failed" });
  });

  it("503 enqueue_failed keeps the run_id, and a retry sends it again", async () => {
    answer = (_call, n) => (n === 1 ? json({ detail: "recorded but not started", code: "enqueue_failed" }, 503) : done("x"));
    const outcome = await recallMemoryStore("s1", { query: "tea", k: 5 });
    expect(outcome).toEqual({ status: "not_started", runId: calls[0].body.run_id, error: "recorded but not started" });
    await recallMemoryStore("s1", { query: "tea", k: 5, run_id: String(calls[0].body.run_id) });
    expect(calls[1].body.run_id).toBe(calls[0].body.run_id);
  });

  it("409 memory_store_archived is an answer; other refusals throw with their status", async () => {
    answer = () => json({ detail: "this memory store is archived; it is not recalled", code: "memory_store_archived" }, 409);
    expect(await recallMemoryStore("s1", { query: "tea", k: 5 })).toEqual({ status: "archived" });
    answer = () => json({ detail: "run_id is already in use", code: "run_id_conflict" }, 409);
    await expect(recallMemoryStore("s1", { query: "tea", k: 5 })).rejects.toMatchObject({ status: 409, message: "run_id is already in use" });
    answer = () => json({ detail: "the policy engine did not answer", code: "authz_unavailable" }, 503);
    await expect(recallMemoryStore("s1", { query: "tea", k: 5 })).rejects.toMatchObject({ status: 503 });
  });

  it("an abort stops the polling", async () => {
    const controller = new AbortController();
    answer = (call) => {
      controller.abort();
      return json({ run_id: call.body.run_id, store_id: "s1", status: "running" }, 202);
    };
    await expect(recallMemoryStore("s1", { query: "tea", k: 5 }, { signal: controller.signal })).rejects.toMatchObject({ name: "AbortError" });
    expect(calls).toHaveLength(1);
  });
});
