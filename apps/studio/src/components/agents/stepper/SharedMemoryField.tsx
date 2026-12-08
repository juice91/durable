"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { Button } from "@/components/ui/Button";
import { Select } from "@/components/ui/Select";
import { listMemoryStores, type MemoryStore } from "@/lib/memoryStores";
import { routes } from "@/lib/routes";
import { MAX_SHARED_MEMORY_STORES, SHARED_MEMORY_MODE_LABEL, type SharedMemoryMode, type SharedMemoryRefSpec } from "../knowledgeMemory";
import { FieldProblem, groupClass, hintClass, legendClass } from "./knowledgeMemoryFields";

const MODES: readonly SharedMemoryMode[] = ["read", "read_write"];

export interface SharedMemoryFieldProps {
  id: string;
  /** The step has been shown: the stores are asked for only then. */
  shown: boolean;
  attached: SharedMemoryRefSpec[];
  onChange: (next: SharedMemoryRefSpec[]) => void;
  problem: string | null;
}

/** The Memory step's "Shared memory" (`memory.shared`): up to 5 stores, each read or read and write. */
export function SharedMemoryField({ id, shown, attached, onChange, problem }: SharedMemoryFieldProps) {
  const [stores, setStores] = useState<MemoryStore[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!shown) return;
    let cancelled = false;
    Promise.resolve()
      .then(() => listMemoryStores())
      .then((items) => {
        if (!cancelled) setStores(items ?? []);
      })
      .catch((reason: unknown) => {
        if (!cancelled) setError(reason instanceof Error ? reason.message : "Failed to load memory stores");
      });
    return () => {
      cancelled = true;
    };
  }, [shown]);

  const offered = (stores ?? []).filter((s) => !s.archived && !attached.some((ref) => ref.store_id === s.id));
  const full = attached.length >= MAX_SHARED_MEMORY_STORES;

  return (
    <fieldset id={id} className={groupClass} aria-describedby={`${id}-problem`}>
      <legend className={legendClass}>Shared memory</legend>
      <p className={hintClass}>
        <Link href={routes.memoryStores()} className="underline underline-offset-4 hover:no-underline">Memory stores</Link> hold facts several agents share. With read and write the agent can also save and forget records. Publishing a version that newly uses a store needs an admin, whose approval grants it.
      </p>
      {error ? <p role="alert" data-testid="shared-memory-error" className="text-label text-destructive-text">{error}</p> : null}
      {attached.length > 0 ? (
        <ul aria-label="Attached memory stores" className="min-w-0 space-y-2">
          {attached.map((ref, index) => {
            const store = stores?.find((s) => s.id === ref.store_id);
            const name = store?.name ?? ref.store_id;
            return (
              <li key={ref.store_id} data-testid={`shared-memory-ref-${index}`} className="flex min-w-0 flex-wrap items-center gap-2 rounded-md border border-border p-2">
                <span className="min-w-0 flex-1">
                  <span className="block break-all text-label font-medium text-foreground">{name}</span>
                  {stores && !store ? <span className="block text-caption text-warning-text">Archived, deleted or not readable by you</span> : null}
                  {store?.description ? <span className="block truncate text-caption text-muted-foreground">{store.description}</span> : null}
                </span>
                <Select
                  value={ref.mode ?? "read"}
                  onValueChange={(mode) => onChange(attached.map((r, i) => (i === index ? { ...r, mode: mode as SharedMemoryMode } : r)))}
                  aria-label={`Mode for ${name}`}
                  size="sm"
                >
                  {MODES.map((mode) => (
                    <option key={mode} value={mode}>{SHARED_MEMORY_MODE_LABEL[mode]}</option>
                  ))}
                </Select>
                <Button type="button" size="sm" variant="ghost" aria-label={`Remove ${name}`} onClick={() => onChange(attached.filter((_, i) => i !== index))}>
                  Remove
                </Button>
              </li>
            );
          })}
        </ul>
      ) : null}
      <Select
        value=""
        onValueChange={(storeId) => {
          if (storeId) onChange([...attached, { store_id: storeId, mode: "read" }]);
        }}
        aria-label="Add a shared memory store"
        placeholder={stores === null && !error ? "Loading stores…" : stores?.length === 0 ? "No memory store yet" : "Add a shared memory store…"}
        disabled={full || offered.length === 0}
        size="sm"
      >
        {offered.map((s) => (
          <option key={s.id} value={s.id}>{s.name}</option>
        ))}
      </Select>
      {full ? <p className={hintClass}>An agent attaches at most {MAX_SHARED_MEMORY_STORES} stores.</p> : null}
      <FieldProblem id={`${id}-problem`} message={problem} />
    </fieldset>
  );
}
