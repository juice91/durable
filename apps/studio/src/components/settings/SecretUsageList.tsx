"use client";

import Link from "next/link";
import React from "react";
import { Badge } from "@/components/ui/Badge";
import { routes } from "@/lib/routes";
import type { SecretInfo, SecretUsage } from "@/lib/secrets";

const KIND_LABEL: Record<SecretUsage["kind"], string> = {
  agent: "Agent",
  workflow: "Workflow",
  mcp_server: "MCP server",
  connection: "Connection",
  webhook_trigger: "Webhook trigger",
  oauth_client: "OAuth client",
};

function hrefOf(use: SecretUsage): string {
  switch (use.kind) {
    case "agent":
      return routes.agentAccess(use.id);
    case "workflow":
      return routes.workflow(use.id);
    case "mcp_server":
      return routes.mcpServer(use.id);
    case "connection":
      return routes.settingsConnection(use.name);
    case "webhook_trigger":
      return routes.webhooks();
    case "oauth_client":
      return routes.settingsApps();
  }
}

function detailOf(use: SecretUsage): string {
  const places = [use.draft ? "draft" : null, ...(use.versions ?? []).map((version) => `v${version}`)].filter(Boolean).join(", ");
  const through = (use.via ?? []).map((child) => `through ${child.name} v${child.version}`).join(", ");
  return [places, through, use.archived ? "archived" : null].filter(Boolean).join(" · ");
}

/** The "Used by" panel of one secret: what refers to it, as far as the caller may see. */
export function SecretUsageList({ secret }: { secret: SecretInfo }) {
  const usages = secret.usages ?? [];
  if (secret.unused && usages.length === 0) {
    return (
      <p className="mt-1">
        <Badge variant="warning">Unused</Badge>
      </p>
    );
  }
  if (usages.length === 0) {
    return (
      <p className="text-caption text-muted-foreground">
        {secret.incomplete ? "No use found, but not every use could be checked" : "Used by resources you cannot see"}
      </p>
    );
  }
  return (
    <div className="mt-1 text-caption text-muted-foreground">
      <p className="flex flex-wrap items-center gap-1.5">
        Used by {secret.unused ? <Badge variant="warning">Unused</Badge> : null}
      </p>
      <ul aria-label={`Used by, ${secret.name}`} className="space-y-0.5">
        {usages.map((use) => (
          <li key={`${use.kind}:${use.id}`} className="break-words">
            {KIND_LABEL[use.kind]}{" "}
            <Link href={hrefOf(use)} className="text-foreground underline underline-offset-4 hover:no-underline">
              {use.name}
            </Link>
            {detailOf(use) ? <span> ({detailOf(use)})</span> : null}
          </li>
        ))}
      </ul>
    </div>
  );
}
