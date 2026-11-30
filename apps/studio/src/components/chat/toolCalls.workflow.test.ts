import { describe, expect, test } from "vitest";
import type { RunEvent } from "@/lib/runs";
import { toolCallInfos } from "./toolCalls";

const event = (type: string, data: Record<string, unknown>, seq: number) => ({ type, data, seq, ts: "2026-01-01T00:00:00Z", run_id: "r" }) as unknown as RunEvent;
const call = event("tool_call", { tool_call_id: "c1", tool_name: "refund" }, 1);
const started = (mode: string) => event("workflow_tool_started", { tool_call_id: "c1", tool_name: "refund", workflow_id: "w1", workflow_name: "Refund", child_run_id: "k1", mode }, 2);

describe("workflow-tool calls in the chat", () => {
  test("a waiting call names the workflow and links the child run until it completes", () => {
    const waiting = toolCallInfos([call, started("wait")], true).get("c1");
    expect(waiting?.workflow).toEqual({ workflowId: "w1", name: "Refund", childRunId: "k1", waiting: true, background: false });
    const done = toolCallInfos([call, started("wait"), event("workflow_tool_completed", { tool_call_id: "c1", status: "completed" }, 3)], true).get("c1");
    expect(done?.workflow?.waiting).toBe(false);
  });

  test("a background call or an ended turn never reads as waiting", () => {
    expect(toolCallInfos([call, started("background")], true).get("c1")?.workflow).toMatchObject({ waiting: false, background: true });
    expect(toolCallInfos([call, started("wait")], false).get("c1")?.workflow?.waiting).toBe(false);
  });

  test("other calls carry no workflow", () => {
    expect(toolCallInfos([call], true).get("c1")?.workflow).toBeUndefined();
  });
});
