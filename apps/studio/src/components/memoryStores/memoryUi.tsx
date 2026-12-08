"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { Badge } from "@/components/ui/Badge";
import { api } from "@/lib/api";
import type { MemoryRecord } from "@/lib/memoryStores";
import { routes } from "@/lib/routes";
import { subjectLabel } from "@/lib/subjects";

export const linkClass = "rounded-sm text-info-text underline underline-offset-4 outline-none hover:no-underline focus-visible:ring-2 focus-visible:ring-ring";

/** The tenant's agents by id, best effort: without them a writer or a grant shows its id. */
export function useAgentList(): { id: string; name: string }[] {
  const [agents, setAgents] = useState<{ id: string; name: string }[]>([]);
  useEffect(() => {
    let live = true;
    Promise.resolve()
      .then(() => api.agents.list())
      .then((items) => {
        if (live && Array.isArray(items)) setAgents(items.map(({ id, name }) => ({ id, name })));
      })
      .catch(() => undefined);
    return () => {
      live = false;
    };
  }, []);
  return agents;
}

/** Who wrote a record: the agent (linked), else the person or API key as recorded. */
export function Writer({ record, agents }: { record: Pick<MemoryRecord, "writer_kind" | "writer_id">; agents: { id: string; name: string }[] }) {
  if (record.writer_kind === "agent") {
    const name = agents.find((agent) => agent.id === record.writer_id)?.name;
    return (
      <Link href={routes.agentIndex(record.writer_id)} className={`break-all ${linkClass}`}>
        {name ?? record.writer_id}
      </Link>
    );
  }
  return <span className="break-all">{record.writer_kind === "api_key" ? `API key ${record.writer_id}` : subjectLabel(record.writer_id)}</span>;
}

/** Active, or why not: replaced by a newer record, or forgotten. */
export function RecordStatus({ record }: { record: MemoryRecord }) {
  if (record.active) return <Badge variant="outline">Active</Badge>;
  return <Badge variant="neutral">{record.superseded_by ? "Superseded" : "Forgotten"}</Badge>;
}
