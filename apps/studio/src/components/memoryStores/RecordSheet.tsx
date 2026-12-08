"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { TraceLink } from "@/components/traces/TraceLink";
import { Button } from "@/components/ui/Button";
import { Sheet, SheetBody, SheetContent, SheetHeader } from "@/components/ui/Sheet";
import { ApiError } from "@/lib/api";
import { forgetMemoryRecord, getMemoryRecord, type MemoryRecord } from "@/lib/memoryStores";
import { routes } from "@/lib/routes";
import { linkClass, RecordStatus, Writer } from "./memoryUi";

export interface RecordSheetProps {
  storeId: string;
  /** The open record's id (from the URL), or null. */
  recordId: string | null;
  agents: { id: string; name: string }[];
  /** The API says the caller may forget (`edit` on the store). */
  mayForget: boolean;
  onOpenChange: (open: boolean) => void;
  onForgotten: () => void;
}

const when = (value: string) => new Date(value).toLocaleString();

/** One record: its full content, as plain text (an agent wrote it), the provenance the platform set, and Forget. */
export function RecordSheet({ storeId, recordId, agents, mayForget, onOpenChange, onForgotten }: RecordSheetProps) {
  const [record, setRecord] = useState<MemoryRecord | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [forgetError, setForgetError] = useState<string | null>(null);
  const seq = useRef(0);

  const load = useCallback(async () => {
    if (!recordId) return;
    const ticket = ++seq.current;
    try {
      const found = await getMemoryRecord(storeId, recordId);
      if (ticket !== seq.current) return;
      setRecord(found);
      setError(null);
    } catch (reason: unknown) {
      if (ticket !== seq.current) return;
      setError(reason instanceof ApiError && reason.status === 404 ? "This record does not exist." : reason instanceof Error ? reason.message : "The record could not be read");
    }
  }, [storeId, recordId]);

  useEffect(() => {
    setRecord(null);
    setError(null);
    setConfirming(false);
    setForgetError(null);
    void load();
    return () => {
      seq.current += 1;
    };
  }, [load]);

  const forget = async () => {
    if (!record) return;
    setBusy(true);
    setForgetError(null);
    try {
      await forgetMemoryRecord(storeId, record.id);
      setConfirming(false);
      onForgotten();
      await load();
    } catch (reason: unknown) {
      setForgetError(reason instanceof Error ? reason.message : "The record could not be forgotten");
    } finally {
      setBusy(false);
    }
  };

  // The record shown must be the one asked for (the previous one lingers for a render after a switch).
  const shown = record && record.id === recordId ? record : null;
  const facts: [string, React.ReactNode][] = shown
    ? [
        ["Subject", shown.subject ?? "—"],
        ["Writer", <Writer key="writer" record={shown} agents={agents} />],
        ["Run", shown.run_id ? <TraceLink key="run" runId={shown.run_id} className={linkClass}>{shown.run_id}</TraceLink> : "—"],
        ["Conversation", shown.conversation_id ?? "—"],
        ["Turn", shown.turn ?? "—"],
        ["End user", shown.resource_id ?? "—"],
        ["Written by", shown.source],
        ["Trust", shown.trust],
        ["Embedding model", shown.embedding_model],
        ["Created", when(shown.created_at)],
        ["Valid from", when(shown.valid_from)],
        ...(shown.invalidated_at ? ([["Inactive since", when(shown.invalidated_at)]] as [string, React.ReactNode][]) : []),
        ...(shown.superseded_by
          ? ([["Superseded by", <Link key="next" href={routes.memoryStore(storeId, { record: shown.superseded_by })} className={linkClass}>{shown.superseded_by}</Link>]] as [string, React.ReactNode][])
          : []),
      ]
    : [];

  return (
    <Sheet open={recordId !== null} onOpenChange={onOpenChange}>
      {recordId !== null ? (
        <SheetContent size="md" data-testid="memory-record-sheet">
          <SheetHeader
            title="Memory record"
            description={<span className="break-all font-mono">{recordId}</span>}
            actions={
              shown?.active && mayForget ? (
                <Button size="sm" variant="ghost" className="text-destructive-text" onClick={() => { setForgetError(null); setConfirming(true); }} data-testid="memory-record-forget">
                  Forget
                </Button>
              ) : null
            }
          />
          <SheetBody className="flex min-w-0 flex-col gap-4">
            {error ? <p role="alert" data-testid="memory-record-error" className="text-label text-destructive-text">{error}</p> : null}
            {!shown && !error ? <p role="status" className="text-body text-muted-foreground">Loading record…</p> : null}
            {shown ? (
              <>
                <div><RecordStatus record={shown} /></div>
                <pre data-testid="memory-record-content" tabIndex={0} aria-label="Record content" className="max-h-96 min-w-0 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-muted/40 p-3 font-mono text-caption text-foreground">
                  {shown.content}
                </pre>
                <dl className="grid min-w-0 grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1 text-label">
                  {facts.map(([label, value]) => (
                    <React.Fragment key={label}>
                      <dt className="text-muted-foreground">{label}</dt>
                      <dd className="min-w-0 break-all text-foreground">{value}</dd>
                    </React.Fragment>
                  ))}
                </dl>
              </>
            ) : null}
          </SheetBody>
          {confirming ? (
            <ConfirmDialog
              title="Forget this record?"
              description="No agent will recall it again. The record stays, marked inactive, and this cannot be undone."
              confirmLabel="Forget"
              destructive
              busy={busy}
              error={forgetError}
              onConfirm={() => void forget()}
              onCancel={() => setConfirming(false)}
            />
          ) : null}
        </SheetContent>
      ) : null}
    </Sheet>
  );
}
