import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DEFAULT_PAGE_STATE } from "@/lib/metrics";
import { RUN_KIND_LABELS } from "@/lib/runs";
import { optionsOf, selectValue } from "@/test/select";
import { MetricsFilterBar } from "./MetricsFilterBar";

afterEach(() => cleanup());

describe("MetricsFilterBar kinds", () => {
  it("offers every run kind, KB source sync included", () => {
    render(<MetricsFilterBar state={{ ...DEFAULT_PAGE_STATE, kind: "kb_source_sync" }} onChange={vi.fn()} range={{ from: "2026-11-01T00:00:00Z", to: "2026-11-08T00:00:00Z" }} />);
    const kind = screen.getByLabelText("Kind");
    expect(optionsOf(kind).map((o) => [o.value, o.textContent])).toEqual([["", "All kinds"], ...Object.entries(RUN_KIND_LABELS)]);
    expect(selectValue(kind)).toBe("kb_source_sync");
  });
});
