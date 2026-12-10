// An operation call on the shared approval card: the platform's card is drawn instead of the raw arguments, Approve sends the
// card's hash, and a 409 about the card says why and shows the card as it is now.
import React from "react";
import "@testing-library/jest-dom";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/approvals", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/approvals")>()),
  decideToolApproval: vi.fn(),
  getApproval: vi.fn(),
  refreshPendingApprovals: vi.fn(async () => undefined),
}));

import { ApiError } from "@/lib/api";
import { decideToolApproval, getApproval, type OperationCardData } from "@/lib/approvals";
import { ApprovalCard, type ApprovalTarget } from "./ApprovalCard";

const CARD: OperationCardData = {
  operation: "workflow.archive",
  title: "Archive workflow 'Nightly digest'",
  target: { kind: "workflow", id: "w1", name: "Nightly digest", studio_url: "/workflows/w1" },
  changes: [],
  effects: ["pauses 1 schedule"],
  widens: [],
  warnings: [],
  undo: "unarchive it in Studio",
  needs: [],
  requested_by: { agent_id: "bot", agent_name: "Ops bot", run_id: "run-1", subject: "alice" },
  why: "Nobody uses it any more.",
  tier: 2,
  expires_at: "2099-01-01T00:00:00+00:00",
};
const HASH = "a".repeat(64);

const tool: Extract<ApprovalTarget, { kind: "tool" }> = {
  kind: "tool",
  runId: "run-1",
  toolCallId: "call-1",
  toolName: "operations__propose",
  args: { operation: "workflow.archive", args: { workflow_id: "w1" }, why: "Nobody uses it any more." },
  deadline: null,
  summary: "Archive workflow 'Nightly digest'\nEffect: pauses 1 schedule",
  card: CARD,
  cardHash: HASH,
};

beforeEach(() => {
  vi.mocked(decideToolApproval).mockReset();
  vi.mocked(decideToolApproval).mockResolvedValue(undefined as never);
  vi.mocked(getApproval).mockReset();
});
afterEach(() => cleanup());

describe("an operation call on the approval card", () => {
  it("draws the platform card instead of the raw arguments", () => {
    render(<ApprovalCard approval={tool} onRefresh={vi.fn()} />);
    expect(screen.getByTestId("operation-card-call-1")).toBeInTheDocument();
    expect(screen.queryByTestId("approval-args-tool-call-1")).toBeNull();
    expect(screen.getByTestId("operation-why-call-1")).toHaveTextContent("Nobody uses it any more.");
  });

  it("approve sends card_hash and the comment", async () => {
    const onDecided = vi.fn();
    render(<ApprovalCard approval={tool} onRefresh={vi.fn()} onDecided={onDecided} />);
    fireEvent.change(screen.getByLabelText(/Comment/), { target: { value: " go ahead " } });
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(decideToolApproval).toHaveBeenCalledWith("run-1", "call-1", "approve", " go ahead ", HASH));
    expect(onDecided).toHaveBeenCalledWith("approved");
  });

  it("an AG-UI submit gets the card hash too", async () => {
    const submit = vi.fn(async () => undefined);
    render(<ApprovalCard approval={tool} onRefresh={vi.fn()} submit={submit} />);
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(submit).toHaveBeenCalledWith("approve", "", HASH));
  });

  it("disables approve for a viewer who may not approve what the card grants", () => {
    const grants = { message: "This version newly uses secret `k`. Approving grants it.", can_approve: false };
    render(<ApprovalCard approval={{ ...tool, card: { ...CARD, grants } }} onRefresh={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Deny" })).toBeEnabled();
  });

  it.each([
    ["changed_since_card", "The workflow changed after this card was written."],
    ["card_required", "Approving this needs the card's hash."],
  ])("a 409 %s says why and shows the refreshed card", async (code, message) => {
    const error = new ApiError(409, message);
    error.apiCode = code;
    vi.mocked(decideToolApproval).mockRejectedValue(error);
    vi.mocked(getApproval).mockResolvedValue({ card: { ...CARD, title: "Archive workflow 'Nightly digest' (now)" }, card_hash: "b".repeat(64) } as never);
    const onConflict = vi.fn();
    const onRefresh = vi.fn();
    render(<ApprovalCard approval={tool} onRefresh={onRefresh} onConflict={onConflict} />);
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(screen.getByTestId("approval-error-tool-call-1")).toHaveTextContent(`${message} The card was refreshed.`));
    expect(onConflict).toHaveBeenCalledWith(`${message} The card was refreshed.`);
    expect(onRefresh).toHaveBeenCalled();
    await waitFor(() => expect(screen.getByTestId("operation-title-call-1")).toHaveTextContent("(now)"));
  });

  it("a card the host did not pass is read from the approval", async () => {
    vi.mocked(getApproval).mockResolvedValue({ card: CARD, card_hash: HASH } as never);
    render(<ApprovalCard approval={{ ...tool, card: null, cardHash: null }} onRefresh={vi.fn()} />);
    expect(await screen.findByTestId("operation-card-call-1")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(decideToolApproval).toHaveBeenCalledWith("run-1", "call-1", "approve", "", HASH));
  });

  it("an approval with no card renders as before: the summary and the arguments", () => {
    render(
      <ApprovalCard
        approval={{ kind: "tool", runId: "run-1", toolCallId: "call-2", toolName: "tickets__create", args: { title: "x" }, deadline: null, summary: "Create a ticket" }}
        onRefresh={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("operation-card-call-2")).toBeNull();
    expect(screen.getByTestId("approval-summary-tool-call-2")).toHaveTextContent("Create a ticket");
    expect(screen.getByTestId("approval-args-tool-call-2")).toBeInTheDocument();
    expect(getApproval).not.toHaveBeenCalled();
  });
});
