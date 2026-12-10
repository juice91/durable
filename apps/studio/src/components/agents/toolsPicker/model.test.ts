import { describe, expect, it } from "vitest";
import type { WorkflowSpec } from "@/lib/workflows";
import { agentWaits, descriptionLines, firstSentence, matchesQuery, mcpRisk, selectAllPlan, triState, workflowTraits } from "./model";

const items = (checked: boolean[], disabled: boolean[] = []) =>
  checked.map((on, index) => ({ key: `k${index}`, checked: on, disabled: disabled[index] ?? false }));

describe("tri-state select-all", () => {
  it("is false with nothing selected (or nothing to select), true with everything, else mixed", () => {
    expect(triState([])).toBe("false");
    expect(triState(items([false, false]))).toBe("false");
    expect(triState(items([true, true]))).toBe("true");
    expect(triState(items([true, false]))).toBe("mixed");
    // A tool the platform disallows can never be ticked, so it does not hold the box at "mixed".
    expect(triState(items([true, false], [false, true]))).toBe("true");
  });

  it("adds every selectable item, up to the cap, else clears what can be cleared", () => {
    expect(selectAllPlan(items([false, true, false], [false, false, true]))).toEqual({ select: true, keys: ["k0"] });
    expect(selectAllPlan(items([true, true]))).toEqual({ select: false, keys: ["k0", "k1"] });
    expect(selectAllPlan(items([false, false, false]), 2)).toEqual({ select: true, keys: ["k0", "k1"] });
    // Full: there is nothing more to add, so the box clears.
    expect(selectAllPlan(items([true, false]), 0)).toEqual({ select: false, keys: ["k0"] });
    // A selected item that cannot be changed stays.
    expect(selectAllPlan(items([true, true], [true, false]))).toEqual({ select: false, keys: ["k1"] });
  });
});

describe("search", () => {
  it("matches every word, in any order, in the name or the summary, ignoring case", () => {
    const item = { name: "HTTP request (http.request)", summary: "Sends one HTTPS request to an outside service." };
    expect(matchesQuery(item, "")).toBe(true);
    expect(matchesQuery(item, "  HTTP.req ")).toBe(true);
    expect(matchesQuery(item, "outside http")).toBe(true);
    expect(matchesQuery(item, "outside feed")).toBe(false);
  });
});

describe("a description behind its disclosure", () => {
  it("breaks into lines at newlines and sentence ends, never inside brackets or quotes", () => {
    const lines = descriptionLines(
      'Send one request. A non-2xx status is a result; put it as secret:<name>. e.g. {a: "x. Y", b: 2} (see. This) done\nSecond paragraph',
    ).map((line) => line.map((part) => part.text).join(""));
    expect(lines).toEqual([
      "Send one request.",
      "A non-2xx status is a result;",
      "put it as secret:<name>.",
      'e.g. {a: "x. Y", b: 2} (see. This) done',
      "Second paragraph",
    ]);
  });

  it("marks code: backticks, braces and identifiers", () => {
    const [line] = descriptionLines("Use `max_redirects` or response_query with {error: {code}} for secret:<name> in plain words");
    expect(line.filter((part) => part.code).map((part) => part.text)).toEqual(["max_redirects", "response_query", "{error: {code}}", "secret:<name>"]);
  });

  it("keeps unbalanced brackets and long text intact", () => {
    const text = "a { b. C d";
    expect(descriptionLines(text).flat().map((part) => part.text).join("")).toContain("{");
    expect(descriptionLines("")).toEqual([]);
  });
});

describe("one-line descriptions of agents, workflows and knowledge bases", () => {
  it("is the first sentence, cut at 120 characters", () => {
    expect(firstSentence("Answer refunds. Be kind.")).toBe("Answer refunds.");
    expect(firstSentence("\n  # Role\nmore")).toBe("# Role");
    expect(firstSentence("word ".repeat(60)).length).toBeLessThanOrEqual(120);
    expect(firstSentence(undefined)).toBe("");
  });
});

describe("what a workflow or agent may do", () => {
  const spec = (steps: unknown[]) => ({ spec_version: 1, name: "w", input_schema: {}, start: "a", steps }) as unknown as WorkflowSpec;

  it("waits for a person with an approval or input step, at any depth; is long-running with a sleep", () => {
    expect(workflowTraits(null)).toEqual({ waits: false, long: false });
    expect(workflowTraits(spec([{ id: "a", type: "tool" }]))).toEqual({ waits: false, long: false });
    expect(workflowTraits(spec([{ id: "a", type: "input" }]))).toEqual({ waits: true, long: false });
    expect(workflowTraits(spec([{ id: "a", type: "loop", body: { start: "b", steps: [{ id: "b", type: "approval" }, { id: "c", type: "sleep" }] } }]))).toEqual({ waits: true, long: true });
  });

  it("an agent waits when its draft gates a tool or can ask a person", () => {
    expect(agentWaits(null)).toBe(false);
    expect(agentWaits({ tools: ["clock.now"] } as never)).toBe(false);
    expect(agentWaits({ tools: ["clock.now"], approvals: { tools: ["clock.now"] } } as never)).toBe(true);
    expect(agentWaits({ tools: ["secrets.request"] } as never)).toBe(true);
    expect(agentWaits({ tools: ["workflows.manage"] } as never)).toBe(true);
    expect(agentWaits({ tools: ["operations.propose"] } as never)).toBe(true);
  });
});

describe("what an MCP tool's annotation hints say", () => {
  const none = { outbound: false, readOnly: false };

  it.each([
    ["no annotations", null],
    ["an empty set of hints", {}],
    ["only destructiveHint false", { destructiveHint: false }],
    ["only openWorldHint false", { openWorldHint: false }],
    ["only idempotentHint", { idempotentHint: true }],
  ])("%s: nothing is claimed", (_label, annotations) => {
    expect(mcpRisk(annotations)).toEqual(none);
  });

  it("read-only only when the server says so and does not also say destructive", () => {
    expect(mcpRisk({ readOnlyHint: true })).toEqual({ outbound: false, readOnly: true });
    expect(mcpRisk({ readOnlyHint: true, openWorldHint: false })).toEqual({ outbound: false, readOnly: true });
    expect(mcpRisk({ readOnlyHint: true, destructiveHint: true })).toEqual({ outbound: true, readOnly: false });
  });

  it("sends data out when stated: not read-only, destructive, or an open world (which a read-only tool may have too)", () => {
    expect(mcpRisk({ readOnlyHint: false })).toEqual({ outbound: true, readOnly: false });
    expect(mcpRisk({ destructiveHint: true })).toEqual({ outbound: true, readOnly: false });
    expect(mcpRisk({ openWorldHint: true })).toEqual({ outbound: true, readOnly: false });
    expect(mcpRisk({ readOnlyHint: true, openWorldHint: true })).toEqual({ outbound: true, readOnly: true });
  });
});
