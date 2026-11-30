import { describe, expect, it } from "vitest";
import React from "react";
import "@testing-library/jest-dom";
import { render, screen } from "@testing-library/react";
import { approvalSubject, type Approval } from "@/lib/approvals";
import { InboxApprovalCard } from "./InboxApprovalCard";

const item = {
  run_id: "child-1", kind: "tool", approval_key: "c1", tool_call_id: "c1", step_id: null, root_run_id: "child-1",
  agent_id: "a", workflow_id: null, tool_name: "ask_parent", args: { question: "May I?" }, prompt: null,
  status: "pending", requested_at: null, deadline: null, decided_at: null, decision: null, decided_by: null,
  run_status: "running",
  asked_by: {
    message_id: "m", reason: "parent_gone", task: "t", child_run_id: "child-1", child_agent_id: "a",
    child_agent_name: "Helper", parent_run_id: "p", parent_agent_id: "b", parent_agent_name: "Boss",
  },
} as Approval;

describe("a child run's question in the inbox", () => {
  it("is listed by who asks", () => {
    expect(approvalSubject(item)).toBe("Question from Helper");
    expect(approvalSubject({ ...item, asked_by: null })).toBe("ask_parent");
  });

  it("opens as a card with its context", () => {
    render(<InboxApprovalCard approval={item} onConflict={() => undefined} onDecided={() => undefined} />);
    expect(screen.getByTestId("approval-question-tool-c1")).toHaveTextContent("May I?");
    expect(screen.getByTestId("approval-asked-by-tool-c1")).toHaveTextContent("The parent run has ended");
  });
});
