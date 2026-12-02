"use client";

import React, { useId } from "react";
import Link from "next/link";
import { routes } from "@/lib/routes";

export const PUBLISH_AGENTS_LABEL = "Publish these agents too";

export interface PublishAgentsChoiceProps {
  /** The step agents with no published version; `agent_id` (when known) makes the name a link. */
  agents: readonly { key: string; name: string; agentId?: string | null }[];
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
}

/**
 * A workflow publish meets agents that are still drafts: names them, with links, and offers to publish them with the
 * workflow (all or nothing). Shared by the workflow page's publish dialog and the Architect's workflow form.
 */
export function PublishAgentsChoice({ agents, checked, onChange, disabled = false }: PublishAgentsChoiceProps) {
  const id = useId();
  if (agents.length === 0) return null;
  return (
    <div data-testid="publish-agents-choice" className="space-y-2 rounded-md border border-warning/40 bg-warning/10 p-3 text-label text-foreground">
      <p>This workflow runs agents that have no published version yet:</p>
      <ul className="list-inside list-disc space-y-1 break-words">
        {agents.map((agent) => (
          <li key={agent.key}>
            {agent.agentId ? (
              <Link href={routes.agentTab(agent.agentId, "editor")} className="underline underline-offset-4">{agent.name}</Link>
            ) : (
              agent.name
            )}
          </li>
        ))}
      </ul>
      <div className="flex items-center gap-2">
        <input id={id} type="checkbox" checked={checked} disabled={disabled} onChange={(event) => onChange(event.target.checked)} className="size-4 accent-primary" />
        <label htmlFor={id} className="font-medium">{PUBLISH_AGENTS_LABEL}</label>
      </div>
      <p className="text-caption text-muted-foreground">
        {checked ? "Their drafts are published first. If one cannot be published, nothing is." : "The workflow cannot be published while these agents are drafts."}
      </p>
    </div>
  );
}
