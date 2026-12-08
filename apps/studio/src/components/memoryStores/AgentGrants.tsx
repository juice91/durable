"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { Select } from "@/components/ui/Select";
import { getResourceAccess } from "@/lib/access";
import { addGrant, getAccess, GRANT_ACCESS_LABEL, removeGrant, type GrantAccess } from "@/lib/agentGrants";
import { mapSettledWithLimit } from "@/lib/agentUsage";
import { ApiError } from "@/lib/api";
import { routes } from "@/lib/routes";
import { linkClass } from "./memoryUi";

/** Agent access reads in flight at once (one per granted agent, for its mode). */
const ACCESS_CONCURRENCY = 4;

interface Grants {
  canManage: boolean;
  /** The granted agents' ids. */
  agentIds: string[];
}

/**
 * The agents granted this store: which may read it and which may also write. An admin adds an agent with a mode and
 * removes grants, through the agent-grant API (as for secrets and MCP servers on an agent's Access list). Nothing is
 * shown when the policy engine keeps no grants.
 */
export function AgentGrants({ storeId, archived, agents }: { storeId: string; archived: boolean; agents: { id: string; name: string }[] }) {
  const [grants, setGrants] = useState<Grants | null>(null);
  const [modes, setModes] = useState<Record<string, GrantAccess>>({});
  const [agentId, setAgentId] = useState("");
  const [mode, setMode] = useState<GrantAccess>("read");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  const load = useCallback(
    async (signal?: AbortSignal) => {
      try {
        const view = await getResourceAccess("memory_store", storeId, signal);
        if (signal?.aborted) return;
        const agentIds = view.supported ? view.used_by.filter((u) => u.kind === "agent").map((u) => u.id) : [];
        setGrants(view.supported ? { canManage: view.can_manage, agentIds } : null);
        setLoadError(null);
        await mapSettledWithLimit(agentIds, ACCESS_CONCURRENCY, async (id) => {
          const status = await getAccess("agent", id, signal);
          const access = status.grants.find((g) => g.kind === "memory_store" && g.id === storeId)?.access;
          if (access && !signal?.aborted) setModes((old) => ({ ...old, [id]: access }));
        });
      } catch (caught) {
        if (!signal?.aborted) setLoadError(caught instanceof ApiError ? caught.message : "The agents' access could not be read.");
      }
    },
    [storeId],
  );
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  if (loadError) return <p role="alert" data-testid="memory-agents-error" className="text-label text-destructive-text">{loadError}</p>;
  if (!grants) return null;

  const nameOf = (id: string) => agents.find((a) => a.id === id)?.name ?? id;
  const offered = agents.filter((a) => !grants.agentIds.includes(a.id));
  const change = async (work: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await work();
      setModes({});
      await load();
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "The change was not saved.");
    } finally {
      setBusy(false);
    }
  };
  const add = () => {
    if (!agentId) return;
    const chosen = agentId;
    setAgentId("");
    void change(() => addGrant("agent", chosen, { kind: "memory_store", name: storeId, access: mode }));
  };

  return (
    <section aria-label="Agents that may use this memory store" data-testid="memory-agents" className="flex min-w-0 flex-col gap-3">
      <h2 className="text-label font-semibold text-foreground">Agents</h2>
      <p className="text-caption text-muted-foreground">
        An agent recalls records with a read grant, and also saves and forgets them with read and write. It must attach the store in its Memory step too.
      </p>
      {grants.agentIds.length === 0 ? (
        <p data-testid="memory-agents-empty" className="text-label text-muted-foreground">No agent may use this store.</p>
      ) : (
        <ul aria-label="Agent grants" className="min-w-0 divide-y divide-border rounded-lg border border-border">
          {grants.agentIds.map((id) => (
            <li key={id} data-testid={`memory-agent-grant-${id}`} className="flex min-w-0 flex-wrap items-center gap-2 px-3 py-2">
              <Link href={routes.agentAccess(id)} className={`min-w-0 flex-1 break-all text-label ${linkClass}`}>{nameOf(id)}</Link>
              {modes[id] ? <Badge variant="outline">{GRANT_ACCESS_LABEL[modes[id]]}</Badge> : null}
              {grants.canManage ? (
                <Button type="button" size="sm" variant="ghost" disabled={busy} aria-label={`Remove ${nameOf(id)}`} onClick={() => void change(() => removeGrant("agent", id, { kind: "memory_store", name: storeId }))}>
                  Remove
                </Button>
              ) : null}
            </li>
          ))}
        </ul>
      )}
      {grants.canManage && !archived ? (
        <div data-testid="memory-agent-add" className="flex min-w-0 flex-wrap items-center gap-2">
          <Select value={agentId} onValueChange={setAgentId} aria-label="Agent" placeholder="Add an agent…" disabled={busy || offered.length === 0} size="sm">
            {offered.map((a) => (
              <option key={a.id} value={a.id}>{a.name}</option>
            ))}
          </Select>
          <Select value={mode} onValueChange={(v) => setMode(v as GrantAccess)} aria-label="Mode" disabled={busy} size="sm">
            {(["read", "write"] as const).map((value) => (
              <option key={value} value={value}>{GRANT_ACCESS_LABEL[value]}</option>
            ))}
          </Select>
          <Button type="button" size="sm" disabled={busy || agentId === ""} onClick={add}>Add agent</Button>
        </div>
      ) : null}
      {error ? <p role="alert" data-testid="memory-agents-change-error" className="text-caption text-destructive-text">{error}</p> : null}
    </section>
  );
}
