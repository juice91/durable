"use client";

import React, { useCallback, useEffect, useId, useRef, useState } from "react";
import Link from "next/link";
import { DataList, type DataListColumn } from "@/components/shared/DataList";
import { TraceLink } from "@/components/traces/TraceLink";
import { Button } from "@/components/ui/Button";
import { Switch } from "@/components/ui/Switch";
import { listMemoryRecords, type MemoryRecord } from "@/lib/memoryStores";
import { routes } from "@/lib/routes";
import { linkClass, RecordStatus, Writer } from "./memoryUi";

// DataList renders this on each row as data-testid (named `testId` so the test-id inventory sees it).
const RECORD_ROW = { testId: "memory-record-row" } as const;

const PREVIEW_CHARS = 160;
const preview = (content: string) => (content.length > PREVIEW_CHARS ? `${content.slice(0, PREVIEW_CHARS)}…` : content);

export interface RecordsTabProps {
  storeId: string;
  agents: { id: string; name: string }[];
  openRecordId: string | null;
  onOpenRecord: (recordId: string) => void;
  /** Bump to read the first page again (a record was forgotten). */
  refreshKey: number;
}

/**
 * A store's records, newest first, a page at a time. Active ones only unless "Include inactive", which adds the
 * superseded (with a link to what replaced them) and forgotten ones. Content is agent-written text: plain text only.
 */
export function RecordsTab({ storeId, agents, openRecordId, onOpenRecord, refreshKey }: RecordsTabProps) {
  const toggleId = useId();
  const [includeInactive, setIncludeInactive] = useState(false);
  const [records, setRecords] = useState<MemoryRecord[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [moreError, setMoreError] = useState<string | null>(null);
  const seq = useRef(0);

  const load = useCallback(async () => {
    const ticket = ++seq.current;
    setLoading(true);
    setLoadingMore(false);
    setMoreError(null);
    try {
      const page = await listMemoryRecords(storeId, { includeInactive });
      if (ticket !== seq.current) return;
      setRecords(page.items);
      setCursor(page.next_cursor);
      setError(null);
    } catch (reason: unknown) {
      if (ticket === seq.current) setError(reason instanceof Error ? reason.message : "Failed to load records");
    } finally {
      if (ticket === seq.current) setLoading(false);
    }
  }, [storeId, includeInactive]);

  useEffect(() => {
    void load();
    return () => {
      seq.current += 1;
    };
  }, [load, refreshKey]);

  const loadMore = async () => {
    if (!cursor) return;
    const ticket = seq.current;
    setLoadingMore(true);
    setMoreError(null);
    try {
      const page = await listMemoryRecords(storeId, { includeInactive, cursor });
      if (ticket !== seq.current) return;
      setRecords((old) => [...old, ...page.items]);
      setCursor(page.next_cursor);
    } catch (reason: unknown) {
      if (ticket === seq.current) setMoreError(reason instanceof Error ? reason.message : "Failed to load more records");
    } finally {
      if (ticket === seq.current) setLoadingMore(false);
    }
  };

  const columns: DataListColumn<MemoryRecord>[] = [
    { id: "content", header: "Content", cell: (r) => <span className="line-clamp-2 min-w-0 whitespace-pre-wrap break-words">{preview(r.content)}</span> },
    ...(includeInactive
      ? [
          {
            id: "status",
            header: "Status",
            cell: (r: MemoryRecord) => (
              <span className="flex min-w-0 flex-col items-start gap-1">
                <RecordStatus record={r} />
                {r.superseded_by ? (
                  <Link href={routes.memoryStore(storeId, { record: r.superseded_by })} className={`text-caption ${linkClass}`}>
                    Replaced by {r.superseded_by.slice(0, 8)}
                  </Link>
                ) : null}
              </span>
            ),
          },
        ]
      : []),
    { id: "subject", header: "Subject", className: "hidden sm:table-cell", cell: (r) => <span className="break-all font-mono text-caption">{r.subject ?? "—"}</span> },
    { id: "writer", header: "Writer", className: "hidden md:table-cell", cell: (r) => <Writer record={r} agents={agents} /> },
    {
      id: "run",
      header: "Run",
      className: "hidden md:table-cell",
      cell: (r) => (r.run_id ? <TraceLink runId={r.run_id} data-testid="memory-record-run" className={linkClass}>Trace</TraceLink> : "—"),
    },
    { id: "created", header: "Created", className: "hidden whitespace-nowrap lg:table-cell", cell: (r) => <span className="text-muted-foreground">{new Date(r.created_at).toLocaleString()}</span> },
    { id: "trust", header: "Trust", className: "hidden lg:table-cell", cell: (r) => r.trust },
  ];

  return (
    <div className="flex min-w-0 flex-col gap-3" data-testid="memory-records">
      <DataList
        label="Records"
        testId="memory-record-list"
        rows={records}
        columns={columns}
        getRowId={(r) => r.id}
        onRowOpen={(r) => onOpenRecord(r.id)}
        getRowLabel={(r) => `Open record: ${preview(r.content)}`}
        getRowTestId={() => RECORD_ROW.testId}
        selectedRowId={openRecordId}
        toolbar={
          <span className="flex items-center gap-2">
            <Switch id={toggleId} checked={includeInactive} onCheckedChange={setIncludeInactive} />
            <label htmlFor={toggleId} className="text-label text-foreground">Include inactive</label>
          </span>
        }
        loading={loading}
        error={error}
        onRetry={() => void load()}
        empty={{ title: includeInactive ? "No records" : "No active records", description: "Agents granted write on this store save records here; people can read and forget them." }}
      />
      {moreError ? <p role="alert" className="text-label text-destructive-text">{moreError}</p> : null}
      {cursor && !loading && !error ? (
        <div>
          <Button onClick={() => void loadMore()} disabled={loadingMore} data-testid="memory-records-more">
            {loadingMore ? "Loading…" : "Load more"}
          </Button>
        </div>
      ) : null}
    </div>
  );
}
