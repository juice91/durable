/** A shared memory write on the timeline: what happened, with links to the store and the record. */
import React from "react";
import "@testing-library/jest-dom";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { RunEvent } from "@/lib/runs";
import { EventTimeline } from "./EventTimeline";

afterEach(() => cleanup());

const event = (seq: number, data: Record<string, unknown>) =>
  ({ run_id: "r1", seq, type: "memory_updated", ts: "2026-11-14T10:00:00Z", data: { scope: "shared", tool_call_id: "t", redacted: 0, ...data } }) as unknown as RunEvent;

describe("EventTimeline: shared memory", () => {
  it("names the write and links the store and the record", () => {
    render(<EventTimeline events={[event(1, { action: "created", store_id: "s1", record_id: "rec1" }), event(2, { action: "forgotten", store_id: "s1", record_id: "rec2" })]} currentPartialText={{}} status="completed" />);
    const [saved, forgotten] = screen.getAllByTestId("event-memory-shared");
    expect(saved).toHaveTextContent("Shared memory record saved");
    expect(within(saved).getByRole("link", { name: "Store" })).toHaveAttribute("href", "/memory/s1");
    expect(within(saved).getByRole("link", { name: "Record" })).toHaveAttribute("href", "/memory/s1?record=rec1");
    expect(forgotten).toHaveTextContent("Shared memory record forgotten");
    expect(screen.queryByText("Working memory updated")).toBeNull();
  });

  it("shows no link without ids", () => {
    render(<EventTimeline events={[event(1, { action: "superseded" })]} currentPartialText={{}} status="completed" />);
    const line = screen.getByTestId("event-memory-shared");
    expect(line).toHaveTextContent("Shared memory record superseded");
    expect(within(line).queryByRole("link")).toBeNull();
  });
});
