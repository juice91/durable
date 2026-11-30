import { describe, expect, it } from "vitest";
import React from "react";
import "@testing-library/jest-dom";
import { cleanup, render, screen } from "@testing-library/react";
import { EventTimeline } from "./EventTimeline";
import type { RunEvent } from "@/lib/runs";

const event = (data: Record<string, unknown>): RunEvent => ({
  seq: 3, type: "subscription_delivery", ts: "2026-11-28T09:00:00Z", data: data as RunEvent["data"],
});

describe("EventTimeline subscription_delivery", () => {
  it("links the turn a subscription started, and says why one was skipped", () => {
    render(<EventTimeline events={[event({ state: "started", turn_run_id: "turn-1", reason: null })]} currentPartialText={{}} />);
    expect(screen.getByTestId("event-subscription-delivery")).toHaveTextContent("Woke a subscribed agent");
    expect(screen.getByTestId("event-subscription-turn-link")).toHaveAttribute("href", expect.stringContaining("turn-1"));
    cleanup();
    render(<EventTimeline events={[event({ state: "skipped", turn_run_id: null, reason: "rate_limited" })]} currentPartialText={{}} />);
    expect(screen.getByTestId("event-subscription-delivery")).toHaveTextContent("Subscription skipped this run: rate limited");
    expect(screen.queryByTestId("event-subscription-turn-link")).not.toBeInTheDocument();
  });
});
