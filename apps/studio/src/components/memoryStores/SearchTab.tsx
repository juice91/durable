"use client";

import React, { useEffect, useId, useRef, useState } from "react";
import Link from "next/link";
import { alertClass, fieldClass, hintClass, labelClass, noticeClass } from "@/components/knowledge/knowledgeUi";
import { EmptyState } from "@/components/shared/EmptyState";
import { TraceLink } from "@/components/traces/TraceLink";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import {
  DEFAULT_SHARED_RECALL_K,
  MAX_RECALL_QUERY_CHARS,
  MAX_RECALL_SUBJECT_CHARS,
  MAX_SHARED_RECALL_K,
  recallMemoryStore,
  type MemoryHit,
  type MemoryRecallOutcome,
  type MemoryRecallRequest,
} from "@/lib/memoryStores";
import { routes } from "@/lib/routes";
import { linkClass, Writer } from "./memoryUi";

export const ARCHIVED_SEARCH_REASON = "An archived store cannot be searched.";
const ARCHIVED_MESSAGE = "This store is archived, so it cannot be searched.";

function matchedLabel(matched: MemoryHit["matched"]): string {
  const vector = matched.includes("semantic");
  if (vector && matched.includes("text")) return "Both";
  return vector ? "Vector" : "Full text";
}

export interface SearchTabProps {
  storeId: string;
  archived: boolean;
  agents: { id: string; name: string }[];
  /** A plain click on a hit's record link: the page opens its Sheet (a modified click follows the link). */
  onOpenRecord?: (recordId: string) => void;
  /** The API refused the search because the store has been archived: the page reads it again. */
  onArchived?: () => void;
  /** The polling cap and interval after a 202 (`recallMemoryStore`'s defaults). */
  pollTimeoutMs?: number;
  pollIntervalMs?: number;
}

/**
 * The search tester: what an agent's `recall_shared_memory` would get from this store (a recorded `memory.search` tool
 * run). Record content was written by agents: it is shown as plain text, never as markdown or HTML.
 */
export function SearchTab({ storeId, archived, agents, onOpenRecord, onArchived, pollTimeoutMs, pollIntervalMs }: SearchTabProps) {
  const id = useId();
  const [query, setQuery] = useState("");
  const [k, setK] = useState(String(DEFAULT_SHARED_RECALL_K));
  const [subject, setSubject] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [answered, setAnswered] = useState<{ outcome: Exclude<MemoryRecallOutcome, { status: "archived" }>; asked: MemoryRecallRequest } | null>(null);
  const abort = useRef<AbortController | null>(null);
  // Leaving the tab stops the request and its polling.
  useEffect(() => () => abort.current?.abort(), []);

  const run = async (asked: MemoryRecallRequest) => {
    abort.current?.abort();
    const controller = new AbortController();
    abort.current = controller;
    setBusy(true);
    setError(null);
    setAnswered(null);
    try {
      const outcome = await recallMemoryStore(storeId, asked, { signal: controller.signal, pollTimeoutMs, pollIntervalMs });
      if (abort.current !== controller) return;
      if (outcome.status === "archived") {
        setError(ARCHIVED_MESSAGE);
        onArchived?.();
        return;
      }
      // A retry must name the same run: keep the id the request went out with.
      setAnswered({ outcome, asked: outcome.status === "not_started" ? { ...asked, run_id: outcome.runId } : asked });
    } catch (reason: unknown) {
      if (abort.current === controller && !controller.signal.aborted) {
        setError(reason instanceof Error ? reason.message : "The search failed");
      }
    } finally {
      if (abort.current === controller && !controller.signal.aborted) setBusy(false);
    }
  };

  const submit = (event: React.FormEvent) => {
    event.preventDefault();
    if (!query.trim()) {
      setError("Type a query.");
      return;
    }
    const count = Number(k);
    if (!Number.isInteger(count) || count < 1 || count > MAX_SHARED_RECALL_K) {
      setError(`k must be a whole number from 1 to ${MAX_SHARED_RECALL_K}.`);
      return;
    }
    if (busy) return; // Enter in a field submits too
    void run({ query: query.trim(), k: count, ...(subject.trim() ? { subject: subject.trim() } : {}) });
  };

  const openRecord = (event: React.MouseEvent, recordId: string) => {
    if (!onOpenRecord || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    onOpenRecord(recordId);
  };

  if (archived) {
    return <p role="status" data-testid="memory-search-archived" className={noticeClass}>{ARCHIVED_MESSAGE}</p>;
  }

  const outcome = answered?.outcome ?? null;
  const hits = outcome?.status === "completed" ? outcome.hits : [];

  return (
    <div className="flex min-w-0 flex-col gap-4" data-testid="memory-search-tab">
      <form noValidate onSubmit={submit} className="flex min-w-0 flex-col gap-3 rounded-lg border border-border bg-surface p-4" aria-label="Search tester" data-testid="memory-search-form">
        <div className="min-w-0 space-y-1">
          <label htmlFor={`${id}-query`} className={labelClass}>Query</label>
          <input id={`${id}-query`} data-testid="memory-search-query" value={query} maxLength={MAX_RECALL_QUERY_CHARS} onChange={(event) => setQuery(event.target.value)} className={fieldClass} placeholder="What does this customer prefer?" />
        </div>
        <div className="grid min-w-0 grid-cols-[repeat(auto-fit,minmax(min(100%,10rem),1fr))] gap-3">
          <div className="min-w-0 space-y-1">
            <label htmlFor={`${id}-k`} className={labelClass}>k</label>
            <input id={`${id}-k`} data-testid="memory-search-k" type="number" min={1} max={MAX_SHARED_RECALL_K} step={1} value={k} onChange={(event) => setK(event.target.value)} className={fieldClass} />
          </div>
          <div className="min-w-0 space-y-1">
            <label htmlFor={`${id}-subject`} className={labelClass}>Subject <span className="font-normal text-muted-foreground">(optional)</span></label>
            <input id={`${id}-subject`} data-testid="memory-search-subject" value={subject} maxLength={MAX_RECALL_SUBJECT_CHARS} onChange={(event) => setSubject(event.target.value)} className={`${fieldClass} font-mono`} placeholder="customer:42" />
          </div>
        </div>
        <p className={hintClass}>What an agent&apos;s <span className="font-mono">recall_shared_memory</span> would get: the k best active records. A subject keeps that subject&apos;s records only.</p>
        {error ? <p role="alert" data-testid="memory-search-error" className={alertClass}>{error}</p> : null}
        <div className="flex flex-wrap items-center justify-end gap-2">
          {busy ? <span className="text-caption text-muted-foreground" role="status">Searching…</span> : null}
          <Button type="submit" variant="primary" disabled={busy} data-testid="memory-search-submit">Search</Button>
        </div>
      </form>

      {answered && outcome ? (
        <section aria-labelledby={`${id}-results`} className="flex min-w-0 flex-col gap-3" data-testid="memory-search-results" data-status={outcome.status}>
          <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
            <h2 id={`${id}-results`} className="text-title font-semibold text-foreground">
              {outcome.status === "completed"
                ? `${hits.length} result${hits.length === 1 ? "" : "s"}`
                : outcome.status === "failed" ? "Search failed" : outcome.status === "running" ? "Still searching" : "Search not started"}
            </h2>
            {outcome.runId && outcome.status !== "not_started" ? (
              <TraceLink runId={outcome.runId} className="text-caption text-info-text hover:underline" data-testid="memory-search-trace">
                Open trace
              </TraceLink>
            ) : null}
          </div>
          {outcome.status === "failed" ? <p role="alert" data-testid="memory-search-failed" className={alertClass}>{outcome.error}</p> : null}
          {outcome.status === "running" ? (
            <p role="status" data-testid="memory-search-running" className={noticeClass}>The search is still running; open its trace to follow it.</p>
          ) : null}
          {outcome.status === "not_started" ? (
            <div role="alert" data-testid="memory-search-not-started" className={`flex flex-wrap items-center justify-between gap-3 ${alertClass}`}>
              <span className="min-w-0 break-words">The search was recorded but could not be started.</span>
              <Button size="sm" onClick={() => void run(answered.asked)} data-testid="memory-search-retry">Retry</Button>
            </div>
          ) : null}
          {outcome.status === "completed" && outcome.notice ? <p data-testid="memory-search-notice" className={noticeClass}>{outcome.notice}</p> : null}
          {outcome.status === "completed" && hits.length === 0 ? (
            outcome.runId ? (
              <EmptyState compact testId="memory-search-empty" title="No records matched" description="Try other words, or no subject." />
            ) : (
              <EmptyState compact testId="memory-search-empty" title="Nothing to search" description="The store holds no active record that could match (with this subject), so no search was run." />
            )
          ) : null}
          <ol className="flex min-w-0 flex-col gap-3">
            {hits.map((hit) => (
              <li key={hit.record_id} data-testid="memory-search-result" className="min-w-0 rounded-lg border border-border bg-surface p-3">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <Badge variant="info" title="Rank fusion score">{hit.score.toFixed(4)}</Badge>
                  <Badge variant="neutral" title="Matched by">{matchedLabel(hit.matched)}</Badge>
                  <Link href={routes.memoryStore(storeId, { tab: "search", record: hit.record_id })} onClick={(event) => openRecord(event, hit.record_id)} data-testid="memory-search-record" className={`ml-auto text-caption ${linkClass}`}>
                    Open record
                  </Link>
                </div>
                <p data-testid="memory-search-content" className="mt-2 min-w-0 whitespace-pre-wrap break-words text-label text-foreground">{hit.content}</p>
                <dl className="mt-2 flex min-w-0 flex-wrap gap-x-4 gap-y-1 text-caption">
                  {([
                    ["Subject", hit.subject ?? "—"],
                    ["Writer", <Writer key="writer" record={hit} agents={agents} />],
                    ["Created", new Date(hit.created_at).toLocaleString()],
                    ["Trust", hit.trust],
                  ] as [string, React.ReactNode][]).map(([label, value]) => (
                    <div key={label} className="flex min-w-0 gap-1">
                      <dt className="text-muted-foreground">{label}</dt>
                      <dd className="min-w-0 break-all text-foreground">{value}</dd>
                    </div>
                  ))}
                </dl>
              </li>
            ))}
          </ol>
        </section>
      ) : null}
    </div>
  );
}
