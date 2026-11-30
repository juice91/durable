import { describe, expect, it, vi } from "vitest";
import React from "react";
import "@testing-library/jest-dom";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ApprovalCard } from "./ApprovalCard";

describe("ApprovalCard for a child run's question", () => {
  it("shows the question and sends the typed answer as the approval comment", async () => {
    const submit = vi.fn().mockResolvedValue(undefined);
    render(
      <ApprovalCard
        approval={{ kind: "tool", runId: "r1", toolCallId: "c1", toolName: "ask_parent", args: { question: "Which laptop?" }, deadline: null }}
        onRefresh={() => undefined}
        submit={submit}
      />,
    );
    expect(screen.getByTestId("approval-question-tool-c1")).toHaveTextContent("Which laptop?");
    expect(screen.getByRole("button", { name: "Decline" })).toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("Your answer (the run reads it)"), "The spare one.");
    await userEvent.click(screen.getByRole("button", { name: "Answer" }));
    await waitFor(() => expect(submit).toHaveBeenCalledWith("approve", "The spare one."));
  });
});

describe("the context of a question that went to a person", () => {
  const approval = { kind: "tool" as const, runId: "child-1", toolCallId: "c1", toolName: "ask_parent", args: { question: "May I?" }, deadline: null };
  const askedBy = {
    message_id: "m", reason: "deadline", task: "Reimage the spare laptop", child_run_id: "child-1", child_agent_id: "a",
    child_agent_name: "Helper", parent_run_id: "parent-1", parent_agent_id: "b", parent_agent_name: "Support lead",
  };

  it("says who asks, for what task, who started it and why a person is asked", () => {
    render(<ApprovalCard approval={{ ...approval, askedBy }} onRefresh={() => undefined} />);
    const context = screen.getByTestId("approval-asked-by-tool-c1");
    expect(context).toHaveTextContent("Asked by Helper");
    expect(context).toHaveTextContent("started by Support lead");
    expect(context).toHaveTextContent("Task: Reimage the spare laptop");
    expect(context).toHaveTextContent("The parent did not answer in time");
    expect(screen.getByRole("link", { name: "Open the asking run" })).toHaveAttribute("href", expect.stringContaining("child-1"));
    expect(screen.getByRole("link", { name: "Open the parent run" })).toHaveAttribute("href", expect.stringContaining("parent-1"));
  });

  it("leaves out a parent the reader may not see", () => {
    render(<ApprovalCard approval={{ ...approval, askedBy: { ...askedBy, reason: "needs_person", parent_run_id: null, parent_agent_id: null, parent_agent_name: null } }} onRefresh={() => undefined} />);
    const context = screen.getByTestId("approval-asked-by-tool-c1");
    expect(context).not.toHaveTextContent("started by");
    expect(context).toHaveTextContent("It asked for a person");
    expect(screen.queryByRole("link", { name: "Open the parent run" })).not.toBeInTheDocument();
  });
});
