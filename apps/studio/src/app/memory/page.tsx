"use client";

import React, { useCallback, useEffect, useId, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { Plus } from "lucide-react";
import { PermissionNotice } from "@/components/access/PermissionNotice";
import { PageHeader } from "@/components/frame/PageHeader";
import { MemoryStoreDialog } from "@/components/memoryStores/MemoryStoreDialog";
import { DataList, type DataListColumn } from "@/components/shared/DataList";
import { useCreateAction } from "@/components/shortcuts/ShortcutsProvider";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { Kbd } from "@/components/ui/Kbd";
import { Switch } from "@/components/ui/Switch";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import { listMemoryStores, type MemoryStore } from "@/lib/memoryStores";
import { navCrumb } from "@/lib/nav";
import { useCan } from "@/lib/permissions";
import { routes } from "@/lib/routes";

/** What "why can't I?" asks about on the list. */
const CREATE_ACTIONS = ["create"] as const;

// DataList renders this on each row as data-testid (named `testId` so the test-id inventory sees it).
const STORE_ROW = { testId: "memory-store-row" } as const;

/**
 * Memory stores (docs/memory/shared-memory.md): the tenant's shared memory stores. A row opens `/memory/{id}`;
 * "New memory store" (`c`) opens a Dialog; "Show archived" adds the retired ones.
 */
export default function MemoryStoresPage() {
  const router = useRouter();
  const archivedId = useId();
  const [items, setItems] = useState<MemoryStore[]>([]);
  const [showArchived, setShowArchived] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const loadSeq = useRef(0);

  const load = useCallback(async () => {
    const ticket = ++loadSeq.current;
    setLoading(true);
    try {
      const stores = await listMemoryStores({ includeArchived: showArchived });
      if (ticket !== loadSeq.current) return;
      setItems(stores);
      setError(null);
    } catch (reason: unknown) {
      if (ticket === loadSeq.current) setError(reason instanceof Error ? reason.message : "Failed to load memory stores");
    } finally {
      if (ticket === loadSeq.current) setLoading(false);
    }
  }, [showArchived]);

  useEffect(() => {
    void load();
    return () => {
      loadSeq.current += 1;
    };
  }, [load]);

  const openCreate = useCallback(() => setCreating(true), []);
  const mayCreate = useCan("memory_store", null, "create");
  useCreateAction(creating || !mayCreate ? null : openCreate);

  const columns: DataListColumn<MemoryStore>[] = [
    {
      id: "name",
      header: "Name",
      sortable: true,
      sortValue: (store) => store.name,
      cell: (store) => (
        <span className="flex min-w-0 flex-col">
          <span className="flex min-w-0 items-center gap-2">
            <span className="truncate font-medium">{store.name}</span>
            {store.archived ? <Badge variant="neutral">Archived</Badge> : null}
          </span>
          {store.description ? <span className="truncate text-caption text-muted-foreground">{store.description}</span> : null}
        </span>
      ),
    },
    {
      id: "model",
      header: "Embedding model",
      sortable: true,
      sortValue: (store) => store.embedding_model,
      className: "hidden max-w-xs md:table-cell",
      cell: (store) => <span className="block truncate font-mono text-caption text-muted-foreground" title={`${store.embedding_model} (${store.dimensions} dims)`}>{store.embedding_model}</span>,
    },
    {
      id: "updated",
      header: "Updated",
      sortable: true,
      sortValue: (store) => store.updated_at,
      className: "hidden whitespace-nowrap sm:table-cell",
      cell: (store) => <span className="text-muted-foreground">{new Date(store.updated_at).toLocaleString()}</span>,
    },
  ];

  return (
    <>
      <PageHeader
        crumbs={[navCrumb("memory", { current: true })]}
        actions={
          mayCreate ? (
            <Button variant="primary" onClick={openCreate} aria-keyshortcuts="c" data-testid="memory-store-new">
              <Plus strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />
              New memory store
              <Kbd className="hidden md:inline-flex">C</Kbd>
            </Button>
          ) : null
        }
      />
      <div className="mx-auto flex w-full min-w-0 max-w-7xl flex-col gap-4 px-4 py-6">
        {mayCreate ? null : <PermissionNotice kind="memory_store" id={null} actions={CREATE_ACTIONS} />}
        <p className="text-body text-muted-foreground">Facts that agents share. Agents granted a store can recall its records and, with write access, save and forget them.</p>
        <DataList
          label="Memory stores"
          testId="memory-store-list"
          rows={items}
          columns={columns}
          getRowId={(store) => store.id}
          getRowHref={(store) => routes.memoryStore(store.id)}
          getRowLabel={(store) => store.name}
          getRowTestId={() => STORE_ROW.testId}
          searchPlaceholder="Search by name or description"
          filterRow={(store, query) => {
            const q = query.toLowerCase();
            return store.name.toLowerCase().includes(q) || (store.description ?? "").toLowerCase().includes(q);
          }}
          toolbar={
            <span className="flex items-center gap-2">
              <Switch id={archivedId} checked={showArchived} onCheckedChange={setShowArchived} />
              <label htmlFor={archivedId} className="text-label text-foreground">Show archived</label>
            </span>
          }
          defaultSort={{ columnId: "name", direction: "asc" }}
          loading={loading}
          error={error}
          onRetry={() => void load()}
          empty={{
            title: "No memory stores yet",
            description: "A shared memory store holds facts that more than one agent may read and write. Create one, grant agents on its Access tab, then attach it in an agent's Memory step.",
            action: mayCreate ? <Button variant="primary" onClick={openCreate}>New memory store</Button> : undefined,
          }}
        />
      </div>
      {creating ? (
        <MemoryStoreDialog
          store={null}
          onClose={() => setCreating(false)}
          onSaved={(store) => {
            setCreating(false);
            router.push(routes.memoryStore(store.id));
          }}
        />
      ) : null}
    </>
  );
}
