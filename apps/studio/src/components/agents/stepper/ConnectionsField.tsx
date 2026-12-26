"use client";

/**
 * The agent's connections (`spec.connections`): the outside services it may call through `http.request`, by name.
 * Publishing grants them. Only connections a step can use are offered; a listed one that no longer works stays visible
 * with why, so it can be removed.
 */
import Link from "next/link";
import React, { useRef } from "react";
import { X } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { Select } from "@/components/ui/Select";
import { listConnections, listServices, usableInSteps } from "@/lib/connections";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import { routes } from "@/lib/routes";
import { useListWhen } from "../toolsPicker/useListWhen";
import { useShownOnce } from "./knowledgeMemoryFields";

/** The API's bound on `spec.connections`. */
export const MAX_AGENT_CONNECTIONS = 32;

async function connectionRows(): Promise<{ name: string; problem: string | null }[]> {
  const [connections, services] = await Promise.all([listConnections(), listServices()]);
  return connections.map((connection) => ({
    name: connection.name,
    problem: !connection.enabled ? "Disabled." : usableInSteps(connection, services) ? null : "A step cannot use this connection.",
  }));
}

export function ConnectionsField({ value, onChange }: { value: readonly string[]; onChange: (next: string[]) => void }) {
  const ref = useRef<HTMLElement>(null);
  const shown = useShownOnce(ref);
  const list = useListWhen(shown, connectionRows, "Failed to load connections");
  const chosen = new Set(value);
  const offered = (list.items ?? []).filter((row) => row.problem === null && !chosen.has(row.name)).map((row) => row.name).sort();
  const problemOf = (name: string): string | null => {
    if (list.items === null) return null;
    const row = list.items.find((item) => item.name === name);
    return row ? row.problem : "No connection with this name.";
  };

  return (
    <section ref={ref} aria-labelledby="agent-connections-heading" data-testid="agent-connections" className="min-w-0 space-y-3 rounded-md border border-border p-4">
      <div>
        <h3 id="agent-connections-heading" className="text-label font-medium text-foreground">Connections</h3>
        <p className="mt-1 text-caption text-muted-foreground">
          Services this agent may call with <code>http.request</code>. Publishing grants them. Set one up under{" "}
          <Link href={routes.settingsTab("connections")} className="underline underline-offset-4 hover:no-underline">
            Settings → Connections
          </Link>
          .
        </p>
      </div>
      {value.length > 0 ? (
        <ul aria-label="Chosen connections" className="flex flex-wrap gap-2">
          {value.map((name) => {
            const problem = problemOf(name);
            return (
              <li key={name} className="flex min-w-0 items-center gap-1 rounded-md border border-border bg-muted py-0.5 pl-2 pr-0.5">
                <span className="min-w-0">
                  <span className="break-all font-mono text-label">{name}</span>
                  {problem ? <span className="block text-caption text-warning-text">{problem}</span> : null}
                </span>
                <Button type="button" variant="ghost" size="sm" aria-label={`Remove connection ${name}`} onClick={() => onChange(value.filter((other) => other !== name))}>
                  <X aria-hidden="true" strokeWidth={ICON_STROKE_WIDTH} className="size-icon" />
                </Button>
              </li>
            );
          })}
        </ul>
      ) : null}
      {list.error ? <p role="alert" className="text-label text-destructive-text">{list.error}</p> : null}
      {value.length >= MAX_AGENT_CONNECTIONS ? (
        <p className="text-caption text-muted-foreground">An agent lists at most {MAX_AGENT_CONNECTIONS} connections.</p>
      ) : (
        <Select
          aria-label="Add a connection"
          value=""
          onValueChange={(name) => {
            if (name && !chosen.has(name)) onChange([...value, name]);
          }}
          className="w-full"
        >
          <option value="">Choose a connection…</option>
          {offered.map((name) => (
            <option key={name} value={name}>
              {name}
            </option>
          ))}
        </Select>
      )}
    </section>
  );
}
