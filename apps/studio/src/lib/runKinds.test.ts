// One run-kind list: every kind the API accepts survives both URL parsers.
import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { pageStateToParams, parsePageState } from "./metrics";
import { isRunKind, RUN_KINDS } from "./runs";
import { parseTraceFilters, traceFiltersToParams } from "./traces";

/** The kinds the API accepts, read from the shared Python list so a new kind there fails here. */
function apiRunKinds(): string[] {
  const schemas = readFileSync(path.resolve(__dirname, "../../../../packages/shared-schemas/src/eap_schemas/__init__.py"), "utf8");
  const literal = /^RunKind = Literal\[([^\]]*)\]/m.exec(schemas);
  return Array.from(literal?.[1].matchAll(/"([a-z_]+)"/g) ?? [], (m) => m[1]);
}

describe("run kinds", () => {
  const kinds = apiRunKinds();

  it("lists exactly the API's kinds", () => {
    expect(kinds).toContain("kb_source_sync");
    expect([...(RUN_KINDS ?? [])].sort()).toEqual([...kinds].sort());
  });

  it.each(kinds)("%s round-trips through the Traces and Metrics URL parsers", (kind) => {
    const url = new URLSearchParams({ kind });
    const traces = parseTraceFilters(url);
    expect(traces.kind).toBe(kind);
    expect(traceFiltersToParams(traces).get("kind")).toBe(kind);
    const metrics = parsePageState(url);
    expect(metrics.kind).toBe(kind);
    expect(pageStateToParams(metrics).get("kind")).toBe(kind);
  });

  it("drops an unknown kind", () => {
    const url = new URLSearchParams({ kind: "toString" });
    expect(parseTraceFilters(url).kind).toBeNull();
    expect(parsePageState(url).kind).toBeNull();
    expect(isRunKind("toString")).toBe(false);
  });
});
