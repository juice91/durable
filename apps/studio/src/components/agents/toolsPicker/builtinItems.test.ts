import { describe, expect, it } from "vitest";
import type { ToolDefinition } from "@/lib/tools";
import { builtinItems } from "./BuiltinToolsSection";

const tool = (id: string, extra: Partial<ToolDefinition> = {}): ToolDefinition => ({
  id, title: id, description: `${id}.`, side_effect: false, external_idempotent: false, input_schema: {}, allowed: true,
  ...extra,
});

describe("builtinItems", () => {
  const tools = [tool("clock.now"), tool("kb.originals.move", { workflow_step_only: true })];

  it("leaves out a tool only a workflow step can call", () => {
    expect(builtinItems(tools, []).map((item) => item.key)).toEqual(["clock.now"]);
  });

  it("keeps one a spec already lists, so it can be removed", () => {
    expect(builtinItems(tools, ["kb.originals.move"]).map((item) => item.key)).toEqual(["clock.now", "kb.originals.move"]);
  });
});
