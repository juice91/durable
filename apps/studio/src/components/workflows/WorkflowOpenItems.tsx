/** The unfinished steps of a workflow draft (an import leaves one per thing it could not convert). Tokens only. */
import React from "react";
import { codeText } from "@/lib/workflowImports";
import { TODO_TOOL_ID } from "@/lib/architect-workflow";
import type { WorkflowSpec } from "@/lib/workflows";

interface Item {
  id: string;
  sourceType: string;
  reason: string;
  /** An MCP tool step without a server: it is finished by choosing one, not by replacing the step. */
  unbound?: boolean;
}

function openItems(steps: unknown): Item[] {
  if (!Array.isArray(steps)) return [];
  return steps.flatMap((step: { id?: string; type?: string; tool_id?: string; server?: string | null; tool?: string; input?: Record<string, unknown>; body?: { steps?: unknown }; branches?: unknown }) => [
    ...(step.tool_id === TODO_TOOL_ID
      ? [{ id: String(step.id), sourceType: String(step.input?.source_node_type ?? ""), reason: String(step.input?.reason ?? "") }]
      : []),
    ...(step.type === "mcp_tool" && !step.server
      ? [{ id: String(step.id), sourceType: String(step.tool ?? ""), reason: "mcp_server_unbound", unbound: true }]
      : []),
    ...openItems(step.body?.steps),
    ...openItems(step.branches),
  ]);
}

export function WorkflowOpenItems({ spec }: { spec: WorkflowSpec | null }) {
  const items = openItems(spec?.steps);
  if (items.length === 0) return null;
  return (
    <section aria-label="Open items" className="mx-4 mt-2 max-h-40 overflow-auto rounded-md border border-border bg-surface p-2 text-label text-foreground">
      <p>
        {items.length} open item{items.length === 1 ? "" : "s"}: the draft cannot be published until each of these steps is replaced
        {items.some((item) => item.unbound) ? " (an MCP tool step: until you choose its MCP server)" : ""}.
      </p>
      <ul className="mt-1 list-inside list-disc space-y-0.5">
        {items.map((item) => (
          <li key={item.id} className="break-words">
            <span className="font-mono">{item.id}</span>: {codeText(item.reason)} (<span className="font-mono">{item.sourceType}</span>)
          </li>
        ))}
      </ul>
    </section>
  );
}
