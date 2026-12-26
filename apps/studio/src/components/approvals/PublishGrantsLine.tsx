"use client";

import React, { useEffect, useState } from "react";
import { getApproval } from "@/lib/approvals";
import type { PublishGrants } from "@/lib/agentGrants";
import { publishWarningsOf } from "@/components/agents/agentCapabilities";
import { PublishWarnings } from "@/components/agents/PublishWarnings";

/** The approval tools that publish a definition: the Architect's, the control plane's `agent.publish` / `workflow.publish`,
 *  and an agent's `workflows__publish` (which may publish the workflow's draft agents with it). */
const PUBLISH_TOOLS = [
  "architect.publish_agent", "architect.publish_workflow", "architect.restore_agent_version", "architect.restore_workflow_version",
  "control.agent_publish", "control.workflow_publish", "workflows.publish",
];

export function isPublishTool(toolName: string): boolean {
  const name = toolName.replace(/__/g, ".");
  return PUBLISH_TOOLS.some((tool) => name === tool || name.endsWith(`.${tool}`));
}

/**
 * The publish card's grant line (docs/iam.md, "Agent and workflow grants"): "This version newly uses MCP server `x`, secret `y`.
 * Approving grants them." The API lists what the draft newly uses and no grant covers yet on the approval it serves
 * (`grants`); an admin's approval is the grant, so a caller who may not approve is told an admin must, and the card disables
 * Approve (`onBlocked`). Its `warnings` about secrets show above it. Nothing is shown when nothing is new and nothing warns,
 * the engine keeps no grants, or the line cannot be read.
 */
export function PublishGrantsLine({ runId, toolCallId, onBlocked }: { runId: string; toolCallId: string; onBlocked?: (blocked: boolean) => void }) {
  const [grants, setGrants] = useState<PublishGrants | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    getApproval(runId, "tool", toolCallId, { signal: controller.signal })
      .then((approval) => {
        const found = (approval as { grants?: PublishGrants | null } | null)?.grants ?? null;
        setGrants(found && (found.message || found.warnings?.length) ? found : null);
        onBlocked?.(Boolean(found && found.message && !found.can_approve));
      })
      .catch(() => undefined); // best effort: the card works without the line
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runId, toolCallId]);
  if (!grants) return null;
  return (
    <>
      <PublishWarnings title="Warnings" warnings={publishWarningsOf(grants)} className="mb-2" />
      <GrantsNotice grants={grants} toolCallId={toolCallId} />
    </>
  );
}

/** The grant line of a card: what it newly grants, and that an admin must approve it when the viewer is not one. */
export function GrantsNotice({ grants, toolCallId }: { grants: { message?: string | null; can_approve?: boolean | null }; toolCallId: string }) {
  if (!grants.message) return null;
  return (
    <div data-testid={`approval-grants-${toolCallId}`} className="mb-2 rounded-md border border-border bg-fill-hover p-2 text-sm text-foreground">
      <p>{grants.message}</p>
      {grants.can_approve === false ? (
        <p role="status" className="mt-1 text-caption text-muted-foreground">
          An admin must approve this publish.
        </p>
      ) : null}
    </div>
  );
}
