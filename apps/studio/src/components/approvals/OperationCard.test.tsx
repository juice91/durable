// The one renderer of an operation card: every field drawn as text, the Bot's reason apart, the truncation said.
import React from "react";
import "@testing-library/jest-dom";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import type { OperationCardData } from "@/lib/approvals";
import { cardBlocksApproval, OperationCard, studioRoute } from "./OperationCard";

const CARD: OperationCardData = {
  operation: "agent.publish",
  title: "Publish agent 'Digest' as version 4",
  target: { kind: "agent", id: "a1", name: "Digest", studio_url: "/agents/a1/editor" },
  changes: [
    { path: "instructions", kind: "changed", before: "Old text", after: "New text" },
    { path: "tools[1]", kind: "added", after: "clock.now" },
    { path: "tools[2]", kind: "removed", before: "shell.run" },
  ],
  changes_truncated: false,
  effects: ["live for every run", "3 published workflows run this agent"],
  grants: null,
  widens: ["adds the tool clock.now"],
  warnings: ["the model has no price"],
  undo: "restore version 3",
  needs: ["publish on the agent"],
  requested_by: { agent_id: "bot", agent_name: "Ops bot", conversation_id: "c1", run_id: "run-1", subject: "alice" },
  why: "The new instructions are ready.",
  tier: 2,
  expires_at: "2099-01-01T00:00:00+00:00",
};

afterEach(() => cleanup());

describe("OperationCard", () => {
  it("renders every card field", () => {
    render(<OperationCard card={CARD} toolCallId="c1" />);
    expect(screen.getByLabelText("Platform card: Publish agent 'Digest' as version 4")).toBeInTheDocument();
    expect(screen.getByText("Platform card")).toBeInTheDocument();
    expect(screen.getByTestId("operation-title-c1")).toHaveTextContent("Publish agent 'Digest' as version 4");
    expect(screen.getByTestId("operation-target-c1")).toHaveTextContent("agent: Digest");
    expect(screen.getByRole("link", { name: "Open in Studio" })).toHaveAttribute("href", "/agents/a1/editor");
    const changes = screen.getByTestId("operation-changes-c1");
    expect(changes).toHaveTextContent("instructions");
    expect(changes).toHaveTextContent("Old text");
    expect(changes).toHaveTextContent("New text");
    expect(changes).toHaveTextContent("tools[1] (added)");
    expect(changes).toHaveTextContent("tools[2] (removed)");
    expect(screen.getByTestId("operation-effects-c1")).toHaveTextContent("3 published workflows run this agent");
    expect(screen.getByTestId("operation-widens-c1")).toHaveTextContent("adds the tool clock.now");
    expect(screen.getByTestId("operation-warnings-c1")).toHaveTextContent("the model has no price");
    expect(screen.getByTestId("operation-undo-c1")).toHaveTextContent("restore version 3");
    expect(screen.getByTestId("operation-needs-c1")).toHaveTextContent("publish on the agent");
    expect(screen.getByTestId("operation-requested-c1")).toHaveTextContent("Requested by Ops bot, acting for alice");
    expect(screen.getByText(/Tier 2/)).toBeInTheDocument();
    expect(screen.queryByTestId("operation-truncated-c1")).toBeNull();
  });

  it("keeps widens and warnings visibly apart from the effects", () => {
    render(<OperationCard card={CARD} toolCallId="c1" />);
    const widens = screen.getByTestId("operation-widens-c1");
    const effects = screen.getByTestId("operation-effects-c1");
    expect(widens).not.toBe(effects);
    expect(widens.className).toContain("border-warning");
    expect(effects.contains(widens)).toBe(false);
  });

  it("escapes hostile names and markup: they are text, no element is created", () => {
    const hostile = "<script>alert(1)</script><img src=x onerror=alert(2)>";
    const huge = "N".repeat(10_000);
    const { container } = render(
      <OperationCard
        card={{ ...CARD, title: hostile, target: { ...CARD.target, name: huge }, why: hostile, effects: [hostile], requested_by: { ...CARD.requested_by, agent_name: hostile } }}
        toolCallId="c1"
      />,
    );
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByTestId("operation-title-c1")).toHaveTextContent(hostile);
    expect(screen.getByTestId("operation-target-c1").textContent).toContain(huge);
    expect(screen.getByTestId("operation-target-c1").querySelectorAll("*").length).toBeLessThanOrEqual(2); // the name and the link, nothing parsed
  });

  it("labels the Bot's reason and keeps it in a block of its own", () => {
    render(<OperationCard card={CARD} toolCallId="c1" />);
    const why = screen.getByTestId("operation-why-c1");
    expect(why).toHaveTextContent("The Bot says");
    expect(why).toHaveTextContent("The new instructions are ready.");
    expect(screen.getByTestId("operation-effects-c1").contains(why)).toBe(false);
  });

  it("shows the truncation notice with a link to the whole", () => {
    render(<OperationCard card={{ ...CARD, changes_truncated: true }} toolCallId="c1" />);
    const notice = screen.getByTestId("operation-truncated-c1");
    expect(notice).toHaveTextContent("More changes than are shown here.");
    expect(notice.querySelector("a")).toHaveAttribute("href", "/agents/a1/editor");
  });

  it("links only to a Studio route", () => {
    expect(studioRoute("/workflows/w1", "http://localhost:3000")).toBe("/workflows/w1");
    expect(studioRoute("//evil.example/x", "http://localhost:3000")).toBeNull();
    expect(studioRoute("https://evil.example/x", "http://localhost:3000")).toBeNull();
    expect(studioRoute("javascript:alert(1)", "http://localhost:3000")).toBeNull();
    expect(studioRoute("http://localhost:3000/agents/a1/editor?x=1", "http://localhost:3000")).toBe("/agents/a1/editor?x=1");
    render(<OperationCard card={{ ...CARD, target: { ...CARD.target, studio_url: "https://evil.example/x" } }} toolCallId="c1" />);
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("draws the grant line and blocks approval when the viewer may not approve what it grants", () => {
    const grants = { message: "This version newly uses MCP server `files`. Approving grants it.", can_approve: false };
    render(<OperationCard card={{ ...CARD, grants }} toolCallId="c1" />);
    expect(screen.getByTestId("approval-grants-c1")).toHaveTextContent("Approving grants it.");
    expect(screen.getByRole("status")).toHaveTextContent("An admin must approve this publish.");
    expect(cardBlocksApproval({ ...CARD, grants })).toBe(true);
    expect(cardBlocksApproval({ ...CARD, grants: { ...grants, can_approve: true } })).toBe(false);
    expect(cardBlocksApproval(CARD)).toBe(false);
  });
});
