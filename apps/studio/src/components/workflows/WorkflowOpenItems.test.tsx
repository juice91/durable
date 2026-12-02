/** The notice a draft with unfinished steps carries (an import's open items). */
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { WorkflowOpenItems } from "./WorkflowOpenItems";
import type { WorkflowSpec } from "@/lib/workflows";

const todo = (id: string, type: string, reason: string) => ({ id, type: "tool", tool_id: "import.todo", input: { source_node_type: type, reason } });
const spec = (steps: unknown[]) => ({ steps }) as unknown as WorkflowSpec;

afterEach(cleanup);

describe("WorkflowOpenItems", () => {
  it("lists each open step, also inside a loop", () => {
    render(<WorkflowOpenItems spec={spec([
      todo("todo_1", "n8n-nodes-base.code", "code_node"),
      { id: "each_1", type: "foreach", body: { steps: [todo("todo_2", "code", "unmapped_node")] } },
      { id: "ret", type: "tool", tool_id: "workflow.return" },
    ])} />);
    const notice = screen.getByRole("region", { name: "Open items" });
    expect(notice).toHaveTextContent("2 open items");
    expect(notice).toHaveTextContent("todo_1");
    expect(notice).toHaveTextContent("n8n-nodes-base.code");
    expect(notice).toHaveTextContent("code");
    expect(notice).toHaveTextContent("todo_2");
    expect(notice).toHaveTextContent(/cannot be published/);
  });

  it("shows nothing for a complete draft", () => {
    const { container } = render(<WorkflowOpenItems spec={spec([{ id: "a", type: "agent" }])} />);
    expect(container).toBeEmptyDOMElement();
    expect(render(<WorkflowOpenItems spec={null} />).container).toBeEmptyDOMElement();
  });
});
