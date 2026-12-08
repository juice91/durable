"use client";

import React, { Suspense, useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useParams, useSearchParams } from "next/navigation";
import { Archive, Pencil } from "lucide-react";
import { PermissionNotice } from "@/components/access/PermissionNotice";
import { ResourceAccessPanel } from "@/components/access/ResourceAccessPanel";
import { PageHeader } from "@/components/frame/PageHeader";
import { AgentGrants } from "@/components/memoryStores/AgentGrants";
import { MemoryStoreDialog } from "@/components/memoryStores/MemoryStoreDialog";
import { useAgentList } from "@/components/memoryStores/memoryUi";
import { RecordSheet } from "@/components/memoryStores/RecordSheet";
import { RecordsTab } from "@/components/memoryStores/RecordsTab";
import { ARCHIVED_SEARCH_REASON, SearchTab } from "@/components/memoryStores/SearchTab";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { EmptyState } from "@/components/shared/EmptyState";
import { TraceSheetHost } from "@/components/traces/TraceSheetHost";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { useUrlSheet } from "@/components/ui/useUrlSheet";
import { ApiError } from "@/lib/api";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import { archiveMemoryStore, getMemoryStore, type MemoryStore } from "@/lib/memoryStores";
import { navCrumb } from "@/lib/nav";
import { usePermissions } from "@/lib/permissions";
import { routes } from "@/lib/routes";
import { MEMORY_RECORD_PARAM, MEMORY_STORE_TAB_PARAM, MEMORY_TRACE_TAB_PARAM, parseMemoryStoreTab } from "@/lib/routes/memoryStores";
import { useAccessEnabled } from "@/lib/useIam";

/** What the caller may do on a store: change it or forget a record (`edit`), retire it (`archive`). */
const STORE_ACTIONS = ["edit", "archive"] as const;

function MemoryStoreView() {
  const params = useParams();
  const searchParams = useSearchParams();
  const tab = parseMemoryStoreTab(searchParams?.get(MEMORY_STORE_TAB_PARAM));
  const id = typeof params.id === "string" ? params.id : "";
  const recordSheet = useUrlSheet(MEMORY_RECORD_PARAM, { history: "push" });
  const accessEnabled = useAccessEnabled();
  const permissions = usePermissions("memory_store", id || undefined, STORE_ACTIONS);
  const agents = useAgentList();

  const [store, setStore] = useState<MemoryStore | null>(null);
  const [notFound, setNotFound] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [archiving, setArchiving] = useState(false);
  const [archiveBusy, setArchiveBusy] = useState(false);
  const [archiveError, setArchiveError] = useState<string | null>(null);
  const [recordsRefresh, setRecordsRefresh] = useState(0);
  const seq = useRef(0);

  const load = useCallback(async () => {
    if (!id) return;
    const ticket = ++seq.current;
    try {
      const found = await getMemoryStore(id);
      if (ticket !== seq.current) return;
      setStore(found);
      setNotFound(false);
      setLoadError(null);
    } catch (reason: unknown) {
      if (ticket !== seq.current) return;
      if (reason instanceof ApiError && reason.status === 404) setNotFound(true);
      else setLoadError(reason instanceof Error ? reason.message : "Failed to load the memory store");
    }
  }, [id]);

  useEffect(() => {
    setStore(null);
    void load();
    return () => {
      seq.current += 1;
    };
  }, [load]);

  const archive = async () => {
    setArchiveBusy(true);
    setArchiveError(null);
    try {
      setStore(await archiveMemoryStore(id));
      setArchiving(false);
    } catch (reason: unknown) {
      setArchiveError(reason instanceof Error ? reason.message : "The memory store could not be archived");
    } finally {
      setArchiveBusy(false);
    }
  };

  const listCrumb = navCrumb("memory");
  if (notFound) {
    return (
      <>
        <PageHeader crumbs={[listCrumb, { label: "Not found" }]} />
        <div className="mx-auto w-full min-w-0 max-w-3xl px-4 py-6">
          <EmptyState
            testId="memory-store-not-found"
            title="Memory store not found"
            description="You may not have access to it, or the link is wrong."
            action={<Button asChild><Link href={routes.memoryStores()}>Back to Memory stores</Link></Button>}
          />
        </div>
      </>
    );
  }

  const live = store !== null && !store.archived;
  const tabs = [
    { href: routes.memoryStore(id), label: "Records", active: tab === "records", testId: "memory-tab-records" },
    // Searching needs the same `read` that loading the store does, so the tab comes with the store.
    ...(store
      ? [{ href: routes.memoryStore(id, { tab: "search" }), label: "Search", active: tab === "search", testId: "memory-tab-search", disabledReason: store.archived ? ARCHIVED_SEARCH_REASON : undefined }]
      : []),
    ...(accessEnabled || tab === "access"
      ? [{ href: routes.memoryStore(id, { tab: "access" }), label: "Access", active: tab === "access", testId: "memory-tab-access" }]
      : []),
  ];

  return (
    <>
      <PageHeader
        crumbs={[listCrumb, { label: store?.name ?? "Memory store" }]}
        documentTitle={store?.name}
        tabs={tabs}
        tabsLabel="Memory store sections"
        actions={
          live ? (
            <>
              {permissions.can("edit") ? (
                <Button onClick={() => setEditing(true)} data-testid="memory-store-edit">
                  <Pencil strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />
                  Edit
                </Button>
              ) : null}
              {permissions.can("archive") ? (
                <Button variant="ghost" onClick={() => { setArchiveError(null); setArchiving(true); }} data-testid="memory-store-archive">
                  <Archive strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />
                  Archive
                </Button>
              ) : null}
            </>
          ) : null
        }
      />
      <div className="mx-auto flex w-full min-w-0 max-w-7xl flex-col gap-4 px-4 py-6">
        {loadError ? (
          <div role="alert" className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-body text-destructive-text">
            <span className="min-w-0">{loadError}</span>
            <Button size="sm" onClick={() => void load()}>Retry</Button>
          </div>
        ) : null}
        {!store && !loadError ? <p className="text-body text-muted-foreground" role="status">Loading memory store…</p> : null}

        {store ? (
          <>
            {store.archived ? (
              <p role="status" data-testid="memory-store-archived" className="flex flex-wrap items-center gap-2 text-body text-muted-foreground">
                <Badge variant="neutral">Archived</Badge>
                No run reads or writes this store; its records stay readable.
              </p>
            ) : null}
            {store.description ? <p className="break-words text-body text-muted-foreground">{store.description}</p> : null}
            <p className="text-caption text-muted-foreground">
              Embedding model <span className="break-all font-mono">{store.embedding_model}</span> ({store.dimensions} dims) · updated {new Date(store.updated_at).toLocaleString()}
            </p>
            <PermissionNotice kind="memory_store" id={store.id} actions={STORE_ACTIONS} />
            {tab === "records" ? (
              <RecordsTab storeId={store.id} agents={agents} openRecordId={recordSheet.value} onOpenRecord={(record) => recordSheet.open(record)} refreshKey={recordsRefresh} />
            ) : tab === "search" ? (
              <SearchTab key={store.id} storeId={store.id} archived={store.archived} agents={agents} onOpenRecord={(record) => recordSheet.open(record)} onArchived={() => void load()} />
            ) : (
              <div className="flex min-w-0 max-w-3xl flex-col gap-6">
                <ResourceAccessPanel kind="memory_store" id={store.id} usedBy={false} />
                <AgentGrants storeId={store.id} archived={store.archived} agents={agents} />
              </div>
            )}
          </>
        ) : null}
      </div>

      {store ? (
        <RecordSheet
          storeId={store.id}
          recordId={recordSheet.value}
          agents={agents}
          mayForget={permissions.can("edit")}
          onOpenChange={recordSheet.onOpenChange}
          onForgotten={() => setRecordsRefresh((n) => n + 1)}
        />
      ) : null}
      {store && editing ? (
        <MemoryStoreDialog
          store={store}
          onClose={() => {
            setEditing(false);
            void load(); // after a refused save the page may be behind
          }}
          onSaved={(saved) => {
            setStore(saved);
            setEditing(false);
          }}
        />
      ) : null}
      {store && archiving ? (
        <ConfirmDialog
          title={`Archive ${store.name}?`}
          description="No run will read or write it any more, and its name becomes free. Its records stay readable. This cannot be undone."
          confirmLabel="Archive"
          destructive
          busy={archiveBusy}
          error={archiveError}
          onConfirm={() => void archive()}
          onCancel={() => setArchiving(false)}
        />
      ) : null}
    </>
  );
}

/**
 * `/memory/:id`: a shared memory store: its header (Edit, Archive) and the tabs Records (default; `?record=<id>` opens a
 * record's Sheet), Search (`?tab=search`, the search tester) and Access (`?tab=access`). The page hosts the trace Sheet, whose tab parameter is `traceTab`.
 */
export default function MemoryStorePage() {
  // useSearchParams (the tab, the record and trace Sheets) needs a Suspense boundary for the static prerender.
  return (
    <Suspense fallback={<p className="p-4 text-muted-foreground">Loading memory store…</p>}>
      <TraceSheetHost tabParam={MEMORY_TRACE_TAB_PARAM}>
        <MemoryStoreView />
      </TraceSheetHost>
    </Suspense>
  );
}
