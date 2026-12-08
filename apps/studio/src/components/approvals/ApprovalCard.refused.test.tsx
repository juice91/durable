// An approval that cannot succeed says so above its buttons and offers to deny it with what to change; every
// approval says when it ends and what happens then.
import React from "react";
import "@testing-library/jest-dom";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/approvals", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/approvals")>()),
  decideToolApproval: vi.fn(),
  refreshPendingApprovals: vi.fn(async () => undefined),
}));

import { decideToolApproval, MAX_TOOL_APPROVAL_COMMENT } from "@/lib/approvals";
import { deadlineMoment, deadlineSentence } from "@/lib/approvalDeadline";
import { toolApprovals } from "@/components/chat/turnCapabilities";
import { expectNoAxeViolations, AXE_TIMEOUT_MS } from "@/test/a11y";
import { ApprovalCard, type ApprovalTarget } from "./ApprovalCard";

const tool: Extract<ApprovalTarget, { kind: "tool" }> = {
  kind: "tool",
  runId: "run-1",
  toolCallId: "call-1",
  toolName: "architect__publish_agent",
  args: { id: "a1" },
  deadline: null,
};
const refusal = {
  code: "model_setting",
  message: "model 'anthropic:example' does not accept a temperature setting.",
  fix: "Remove temperature from the agent's model settings.",
};
const OLD_SUMMARY =
  "Publish agent a1 as version 1. It would be refused now: model 'anthropic:example' does not accept a temperature setting; remove temperature from the agent's model settings.";

beforeEach(() => {
  vi.mocked(decideToolApproval).mockReset();
  vi.mocked(decideToolApproval).mockResolvedValue(undefined as never);
});
afterEach(() => cleanup());

describe("a card for a call that would be refused", () => {
  it("says approving will fail, with the reason and the fix, above the buttons", () => {
    render(<ApprovalCard approval={{ ...tool, refusal }} onRefresh={vi.fn()} />);
    const warning = screen.getByTestId("approval-refusal-tool-call-1");
    expect(warning).toHaveTextContent(
      "Approving will fail: model 'anthropic:example' does not accept a temperature setting. Remove temperature from the agent's model settings.",
    );
    const approve = screen.getByRole("button", { name: "Approve" });
    expect(warning.compareDocumentPosition(approve) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // Approve stays available, but the suggested action comes first and is the primary one.
    const suggested = screen.getByRole("button", { name: "Deny and ask to fix" });
    expect(suggested.compareDocumentPosition(approve) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(suggested.className).toContain("bg-primary");
    expect(approve.className).not.toContain("bg-primary");
    expect(approve).toBeEnabled();
  });

  it("denies with a comment that tells the agent what to change", async () => {
    render(<ApprovalCard approval={{ ...tool, refusal }} onRefresh={vi.fn()} />);
    const comment =
      "Denied because this call would be refused: model 'anthropic:example' does not accept a temperature setting. Remove temperature from the agent's model settings. Fix that, then ask again.";
    expect(screen.getByTestId("approval-refusal-comment-tool-call-1")).toHaveTextContent(comment);
    fireEvent.click(screen.getByRole("button", { name: "Deny and ask to fix" }));
    await waitFor(() => expect(decideToolApproval).toHaveBeenCalledWith("run-1", "call-1", "deny", comment));
  });

  it("sends the person's own comment when they typed one", async () => {
    const submit = vi.fn(async () => undefined);
    render(<ApprovalCard approval={{ ...tool, refusal }} onRefresh={vi.fn()} submit={submit} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Use another model." } });
    fireEvent.click(screen.getByRole("button", { name: "Deny and ask to fix" }));
    await waitFor(() => expect(submit).toHaveBeenCalledWith("deny", "Use another model."));
  });

  it("keeps the generated comment within the limit", async () => {
    render(<ApprovalCard approval={{ ...tool, refusal: { ...refusal, message: "x".repeat(900) } }} onRefresh={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Deny and ask to fix" }));
    await waitFor(() => expect(decideToolApproval).toHaveBeenCalled());
    expect(vi.mocked(decideToolApproval).mock.calls[0][3]!.length).toBeLessThanOrEqual(MAX_TOOL_APPROVAL_COMMENT);
  });

  it("shows a failed denial on the card", async () => {
    vi.mocked(decideToolApproval).mockRejectedValue(new Error("offline"));
    render(<ApprovalCard approval={{ ...tool, refusal }} onRefresh={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Deny and ask to fix" }));
    expect(await screen.findByTestId("approval-error-tool-call-1")).toHaveTextContent("offline");
  });

  it("reads the refusal from the summary of a card raised without the field", async () => {
    render(<ApprovalCard approval={{ ...tool, summary: OLD_SUMMARY }} onRefresh={vi.fn()} />);
    expect(screen.getByTestId("approval-refusal-tool-call-1")).toHaveTextContent(
      "Approving will fail: model 'anthropic:example' does not accept a temperature setting; remove temperature from the agent's model settings.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Deny and ask to fix" }));
    await waitFor(() => expect(decideToolApproval).toHaveBeenCalled());
    expect(vi.mocked(decideToolApproval).mock.calls[0][3]).toContain("remove temperature");
  });

  it("does not read a refusal into another tool's summary, or an ordinary one", () => {
    const { rerender } = render(<ApprovalCard approval={{ ...tool, toolName: "http__request", summary: OLD_SUMMARY }} onRefresh={vi.fn()} />);
    expect(screen.queryByTestId("approval-refusal-tool-call-1")).toBeNull();
    rerender(<ApprovalCard approval={{ ...tool, summary: "Publish agent a1 as version 1." }} onRefresh={vi.fn()} />);
    expect(screen.queryByTestId("approval-refusal-tool-call-1")).toBeNull();
    expect(screen.queryByRole("button", { name: "Deny and ask to fix" })).toBeNull();
    expect(screen.getByRole("button", { name: "Approve" }).className).toContain("bg-primary");
  });

  it("reads the field of a waiting event", () => {
    const [state] = toolApprovals([
      { seq: 0, type: "tool_approval_waiting", ts: "2026-12-04T00:00:00Z", data: { tool_call_id: "c", tool_name: "architect__publish_agent", args: {}, refusal } as never },
    ]);
    expect(state.refusal).toEqual(refusal);
  });

  it("has no axe violations", async () => {
    const { container } = render(<ApprovalCard approval={{ ...tool, refusal }} onRefresh={vi.fn()} />);
    await expectNoAxeViolations(container);
  }, AXE_TIMEOUT_MS);
});

describe("an approval's deadline", () => {
  // Local-time constructors, read inside the tests (the suite's time zone applies there): the sentences are in the
  // reader's time zone.
  const at = (day: number, hour: number, minute = 0) => new Date(2026, 11, day, hour, minute);
  const noon = () => at(4, 12).getTime();
  const clock = (date: Date) => new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" }).format(date);

  it("names the day in local time", () => {
    const [now, today, tomorrow, later] = [noon(), at(4, 22, 31), at(5, 10, 31), at(9, 10, 31)];
    expect(deadlineMoment(today.toISOString(), now)).toBe(`${clock(today)} today`);
    expect(deadlineMoment(tomorrow.toISOString(), now)).toBe(`${clock(tomorrow)} tomorrow`);
    const day = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" }).format(later);
    expect(deadlineMoment(later.toISOString(), now)).toBe(`${clock(later)} on ${day}`);
    expect(deadlineMoment(null, now)).toBeNull();
    expect(deadlineMoment("not a date", now)).toBeNull();
  });

  it("says what happens then, by kind of card", () => {
    const [now, tomorrow] = [noon(), at(5, 10, 31)];
    const iso = tomorrow.toISOString();
    const moment = `${clock(tomorrow)} tomorrow`;
    expect(deadlineSentence("tool", iso, now)).toBe(`If nobody decides by ${moment}, it is denied.`);
    expect(deadlineSentence("question", iso, now)).toBe(`If nobody answers by ${moment}, it is declined.`);
    expect(deadlineSentence("step", iso, now)).toBe(`If nobody decides by ${moment}, the run fails.`);
    expect(deadlineSentence("input", iso, now)).toBe(`If nobody answers by ${moment}, the run fails.`);
    const past = at(4, 9);
    expect(deadlineSentence("tool", past.toISOString(), now)).toBe(`The deadline (${clock(past)} today) has passed: it is denied.`);
    expect(deadlineSentence("tool", null, now)).toBeNull();
  });

  it("is written on a tool card and on a step card that has no other timeout line", () => {
    const deadline = new Date(Date.now() + 90 * 60_000).toISOString();
    render(<ApprovalCard approval={{ ...tool, deadline }} onRefresh={vi.fn()} />);
    expect(screen.getByTestId("approval-expiry-tool-call-1")).toHaveTextContent(deadlineSentence("tool", deadline, Date.now())!);
    cleanup();
    const step = { kind: "step" as const, runId: "run-1", stepId: "gate", prompt: "?", deadline };
    render(<ApprovalCard approval={step} onRefresh={vi.fn()} />);
    expect(screen.getByTestId("approval-expiry-gate")).toHaveTextContent("the run fails.");
    cleanup();
    render(<ApprovalCard approval={{ ...step, onTimeout: "approve" }} onRefresh={vi.fn()} />);
    expect(screen.queryByTestId("approval-expiry-gate")).toBeNull();
    expect(screen.getByTestId("approval-on-timeout-gate")).toHaveTextContent("Approved automatically");
  });

  it("is absent without a deadline", () => {
    render(<ApprovalCard approval={tool} onRefresh={vi.fn()} />);
    expect(screen.queryByTestId("approval-expiry-tool-call-1")).toBeNull();
  });
});
