// The runs client throws the one Studio ApiError (lib/api) and reports policy refusals, like every other client.
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "./api";
import { onRefusal, type Refusal } from "./refusals";
import { getRun, listEvents, listRuns, startRun, subscribeRun } from "./runs";

const answer = (status: number, body: unknown) =>
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } })));

const failure = (call: Promise<unknown>) => call.then(() => { throw new Error("expected a failure"); }, (reason: unknown) => reason as ApiError);

let stop: () => void = () => undefined;
function refusals(): Refusal[] {
  const seen: Refusal[] = [];
  stop = onRefusal((r) => seen.push(r));
  return seen;
}

afterEach(() => {
  stop();
  vi.unstubAllGlobals();
});

describe("runs client errors", () => {
  it.each([
    ["getRun", () => getRun("run-1")],
    ["listRuns", () => listRuns()],
    ["listEvents", () => listEvents("run-1")],
    ["startRun", () => startRun("agent-1", "run-1", "hi")],
  ])("%s throws lib/api's ApiError", async (_name, call) => {
    answer(404, { detail: "Run not found" });
    const error = await failure(call());
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 404, message: "Run not found" });
  });

  it("reports a policy 403 to the refusal notice", async () => {
    const seen = refusals();
    answer(403, { detail: "Forbidden", refused: { action: "read", kind: "agent", id: "a-1" } });
    await failure(getRun("run-1"));
    expect(seen).toEqual([{ type: "refused", action: "read", kind: "agent", id: "a-1" }]);
  });

  it("reports a 503 authz_unavailable to the refusal notice", async () => {
    const seen = refusals();
    answer(503, { detail: "Authorization unavailable", code: "authz_unavailable" });
    await failure(listEvents("run-1"));
    expect(seen).toEqual([{ type: "unavailable" }]);
  });

  it("keeps a 422's details and reads detail.message", async () => {
    answer(422, { detail: [{ loc: ["body", "input"], msg: "Field required" }] });
    expect(await failure(startRun("agent-1", "run-1", ""))).toMatchObject({
      message: "Field required",
      details: [{ loc: ["body", "input"], msg: "Field required" }],
    });
    answer(409, { detail: { message: "Agent is archived" } });
    expect((await failure(startRun("agent-1", "run-1", "hi"))).message).toBe("Agent is archived");
  });
});

describe("run stream errors", () => {
  /** Subscribes against `responses` (the last one repeats) and returns what the handlers and the notice got. */
  async function stream(responses: [number, unknown][], attempts: number) {
    let calls = 0;
    const fetchMock = vi.fn(async () => {
      const [status, body] = responses[Math.min(calls++, responses.length - 1)];
      return new Response(JSON.stringify(body), { status });
    });
    vi.stubGlobal("fetch", fetchMock);
    const seen = refusals();
    const errors: unknown[] = [];
    const unsubscribe = subscribeRun("r1", { onError: (e) => errors.push(e) }, { baseDelayMs: 1, maxDelayMs: 1 });
    await vi.waitFor(() => expect(errors.length).toBeGreaterThanOrEqual(attempts));
    unsubscribe();
    return { seen, errors, fetchMock };
  }

  const refused: [number, unknown] = [403, { detail: "Forbidden", refused: { action: "read", kind: "agent", id: "a-1" } }];
  const unavailable: [number, unknown] = [503, { detail: "Authorization unavailable", code: "authz_unavailable" }];

  it("gives onError lib/api's ApiError and keeps retrying", async () => {
    const { errors, fetchMock } = await stream([[500, { detail: "boom" }]], 3);
    expect(errors[0]).toBeInstanceOf(ApiError);
    expect(errors[0]).toMatchObject({ status: 500, message: "boom" });
    expect(errors[2]).toMatchObject({ status: 500, message: "boom" });
    expect(fetchMock.mock.calls.length).toBeGreaterThanOrEqual(3);
  });

  it.each([
    ["a policy 403", refused, { type: "refused", action: "read", kind: "agent", id: "a-1" }],
    ["a 503 authz_unavailable", unavailable, { type: "unavailable" }],
  ])("reports %s once, not on every retry", async (_name, response, refusal) => {
    const { seen } = await stream([response], 3);
    expect(seen).toEqual([refusal]);
  });

  it("reports a refusal that replaces another failure of the same status", async () => {
    const { seen } = await stream([[503, { detail: "starting" }], unavailable], 3);
    expect(seen).toEqual([{ type: "unavailable" }]);
  });

  it("reports the refusal again after a connection succeeded in between", async () => {
    const { seen } = await stream([unavailable, [200, {}], unavailable], 2);
    expect(seen).toEqual([{ type: "unavailable" }, { type: "unavailable" }]);
  });
});
