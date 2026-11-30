import { describe, expect, it } from "vitest";
import React from "react";
import "@testing-library/jest-dom";
import { cleanup, render, screen } from "@testing-library/react";
import { EventTimeline } from "./EventTimeline";
import type { RunEvent } from "@/lib/runs";

const show = (type: RunEvent["type"], data: Record<string, unknown>) =>
  render(
    <EventTimeline
      events={[{ seq: 3, type, ts: "2026-11-29T09:00:00Z", data: data as RunEvent["data"] }]}
      currentPartialText={{}}
    />,
  );

const base = { message_id: "m1", kind: "send", direction: "to_child", peer_run_id: "run-2" };

describe("EventTimeline agent messages", () => {
  it("shows what was sent and received, with a link to the other run", () => {
    show("agent_message_sent", { ...base, body: "also check the charger" });
    expect(screen.getByTestId("event-agent-message")).toHaveTextContent("Message to the child run");
    expect(screen.getByTestId("event-agent-message")).toHaveTextContent("also check the charger");
    expect(screen.getByTestId("event-agent-message-peer")).toHaveAttribute("href", expect.stringContaining("run-2"));
    cleanup();
    show("agent_message_received", { ...base, body: "<b>plain text</b>" });
    expect(screen.getByTestId("event-agent-message")).toHaveTextContent("Message from the parent run");
    expect(screen.getByTestId("event-agent-message")).toHaveTextContent("<b>plain text</b>");
  });

  it("says when a message was blocked, carried by the input or not delivered", () => {
    show("agent_message_received", { ...base, blocked: true });
    expect(screen.getByTestId("event-agent-message")).toHaveTextContent("Blocked by the input processors");
    cleanup();
    show("agent_message_received", { ...base, in_input: true });
    expect(screen.getByTestId("event-agent-message")).toHaveTextContent("Carried by this turn");
    cleanup();
    show("agent_question_escalated", { message_id: "m1", reason: "parent_gone" });
    expect(screen.getByTestId("event-agent-message")).toHaveTextContent("Question sent to a person: parent gone");
    cleanup();
    show("agent_message_undelivered", { message_id: "m1", reason: "agent_message_child_cancelled" });
    expect(screen.getByTestId("event-agent-message")).toHaveTextContent("Message not delivered: child cancelled");
  });
});
