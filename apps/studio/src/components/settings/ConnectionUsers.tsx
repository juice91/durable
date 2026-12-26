"use client";

import Link from "next/link";
import React, { useEffect, useState } from "react";
import type { ConnectionUser } from "@/lib/connections";
import { sourceKnowledgeBases } from "@/lib/kbSources";
import { routes } from "@/lib/routes";

const KIND_LABEL: Record<ConnectionUser["kind"], string> = { agent: "Agent", workflow: "Workflow", knowledge_source: "Knowledge source" };

/** source id -> its knowledge base's id (the usage answer names the source only), read once it is needed. */
export function useSourceBases(needed: boolean): Record<string, string> {
  const [bases, setBases] = useState<Record<string, string>>({});
  useEffect(() => {
    if (!needed) return;
    let live = true;
    sourceKnowledgeBases().then(
      (found) => live && setBases(found),
      () => undefined,
    );
    return () => {
      live = false;
    };
  }, [needed]);
  return bases;
}

function hrefOf(user: ConnectionUser, sourceBases: Record<string, string>): string | null {
  if (user.kind === "agent") return routes.agentAccess(user.id);
  if (user.kind === "workflow") return routes.workflow(user.id);
  const base = sourceBases[user.id];
  return base ? routes.knowledgeBase(base, { tab: "sources" }) : null;
}

/** What uses a connection, each linked to its page where there is one. */
export function ConnectionUsers({ users, sourceBases, label }: { users: readonly ConnectionUser[]; sourceBases: Record<string, string>; label: string }) {
  return (
    <ul aria-label={label} className="space-y-0.5">
      {users.map((user) => {
        const href = hrefOf(user, sourceBases);
        return (
          <li key={`${user.kind}:${user.id}`} className="break-words">
            {KIND_LABEL[user.kind] ?? user.kind}{" "}
            {href ? (
              <Link href={href} className="text-foreground underline underline-offset-4 hover:no-underline">
                {user.name}
              </Link>
            ) : (
              <span className="text-foreground">{user.name}</span>
            )}
          </li>
        );
      })}
    </ul>
  );
}
