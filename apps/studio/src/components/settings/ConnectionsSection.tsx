"use client";

import { useSearchParams } from "next/navigation";
import React, { useCallback, useEffect, useRef, useState } from "react";
import { Plus } from "lucide-react";
import { PermissionNotice } from "@/components/access/PermissionNotice";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { ConflictNotice } from "@/components/shared/ConflictNotice";
import { DataList, type DataListColumn } from "@/components/shared/DataList";
import { DateTime } from "@/components/shared/DateTime";
import { RowMenu } from "@/components/shared/RowMenu";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { DropdownMenuItem } from "@/components/ui/DropdownMenu";
import { toast } from "@/components/ui/Toaster";
import { hostOf } from "@/lib/connectionForm";
import {
  ConnectionError,
  checkConnection,
  checkText,
  deleteConnection,
  listConnections,
  listServices,
  resultText,
  updateConnection,
  type CheckResult,
  type Connection,
  type ConnectionUser,
  type ServiceInfo,
} from "@/lib/connections";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import { useCan } from "@/lib/permissions";
import { useConflict } from "@/lib/useConflict";
import { ConnectionForm } from "./ConnectionForm";
import { ConnectionUsers, useSourceBases } from "./ConnectionUsers";

function errorText(reason: unknown, fallback: string): string {
  return reason instanceof Error && reason.message ? reason.message : fallback;
}

const serviceTitle = (services: readonly ServiceInfo[], id: string): string => services.find((item) => item.id === id)?.title ?? id;

function StatusChip({ connection }: { connection: Connection }) {
  if (!connection.enabled) return <Badge variant="neutral">Disabled</Badge>;
  if (connection.last_status === "ok") return <Badge variant="success">OK</Badge>;
  if (connection.last_status === "error") return <Badge variant="destructive">Error</Badge>;
  return <Badge variant="outline">Not checked</Badge>;
}

function UsedBy({ connection, sourceBases }: { connection: Connection; sourceBases: Record<string, string> }) {
  const users = connection.used_by ?? [];
  if (connection.unused) return <Badge variant="warning">Unused</Badge>;
  if (users.length === 0) return <span className="text-caption text-muted-foreground">Used by resources you cannot see</span>;
  return (
    <span className="block min-w-28 text-caption text-muted-foreground">
      <ConnectionUsers users={users} sourceBases={sourceBases} label={`Used by, ${connection.name}`} />
    </span>
  );
}

/** The "Used by" column in short, under the name, where a narrow screen hides the column. */
function NarrowUse({ connection }: { connection: Connection }) {
  const count = connection.used_by?.length ?? 0;
  return (
    <span data-testid="connection-use-narrow" className="mt-0.5 block text-caption text-muted-foreground sm:hidden">
      {connection.unused ? <Badge variant="warning">Unused</Badge> : count === 0 ? "In use" : count === 1 ? "1 user" : `${count} users`}
    </span>
  );
}

/** What "why can't I?" asks about on the connection list. */
const CONNECTION_ACTIONS = ["manage_connections"] as const;

/**
 * Settings → Connections: the outside services workflow steps, agents and knowledge-base sources call. A connection
 * holds `secret:<name>` references to stored secrets, never a value; it is set up in one form, new secrets included.
 */
export function ConnectionsSection() {
  const manages = useCan("tenant", null, "manage_connections");
  const linked = useSearchParams()?.get("connection") ?? "";
  const [connections, setConnections] = useState<Connection[] | null>(null);
  const [services, setServices] = useState<ServiceInfo[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [sheet, setSheet] = useState<{ editing: Connection | null } | null>(null);
  const [checks, setChecks] = useState<Record<string, { busy: boolean; result?: CheckResult; error?: string }>>({});
  const [status, setStatus] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<Connection | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteError, setDeleteError] = useState<{ text: string; users: ConnectionUser[] } | null>(null);
  const loadSeq = useRef(0);
  const headingRef = useRef<HTMLHeadingElement>(null);

  const sourceBases = useSourceBases(
    [...(connections ?? []).flatMap((item) => item.used_by ?? []), ...(deleteError?.users ?? [])].some((user) => user.kind === "knowledge_source"),
  );

  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      const [listed, offered] = await Promise.all([listConnections({ usages: true }), listServices()]);
      if (seq !== loadSeq.current) return;
      setConnections(listed);
      setServices(offered);
      setLoadError(null);
    } catch (reason: unknown) {
      if (seq === loadSeq.current) setLoadError(errorText(reason, "Could not load connections"));
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  const check = async (connection: Connection) => {
    setChecks((all) => ({ ...all, [connection.id]: { busy: true } }));
    try {
      const result = await checkConnection(connection.id);
      setChecks((all) => ({ ...all, [connection.id]: { busy: false, result } }));
      void load();
    } catch (reason: unknown) {
      setChecks((all) => ({ ...all, [connection.id]: { busy: false, error: errorText(reason, "The check could not run") } }));
    }
  };

  const toggleConflict = useConflict<Connection>({ onSaved: () => void load() });
  const toggle = async (connection: Connection) => {
    try {
      const saved = await toggleConflict.guard(() => updateConnection(connection.id, { enabled: !connection.enabled }));
      if (saved === undefined) return; // held: the notice offers reload or overwrite
      setStatus(`Connection ${connection.name} ${connection.enabled ? "disabled" : "enabled"}.`);
      void load();
    } catch (reason: unknown) {
      setStatus(errorText(reason, "The connection could not be changed"));
    }
  };

  const remove = async (connection: Connection) => {
    if (deleteBusy) return;
    setDeleteBusy(true);
    setDeleteError(null);
    try {
      await deleteConnection(connection.id);
      setDeleting(null);
      setStatus(`Connection ${connection.name} deleted.`);
      toast.success("Connection deleted");
      void load();
    } catch (reason: unknown) {
      if (reason instanceof ConnectionError && reason.code === "connection_not_found") {
        setDeleting(null);
        setStatus(`Connection ${connection.name} no longer exists.`);
        void load();
      } else if (reason instanceof ConnectionError && reason.code === "connection_in_use") {
        setDeleteError({ text: reason.users.length > 0 ? "Still in use. Change or remove these first." : "Still in use. Change or remove what uses it first.", users: reason.users });
      } else {
        setDeleteError({ text: errorText(reason, "The connection could not be deleted"), users: [] });
      }
    } finally {
      setDeleteBusy(false);
    }
  };

  const columns: DataListColumn<Connection>[] = [
    {
      id: "name",
      header: "Name",
      sortable: true,
      sortValue: (c) => c.name,
      cell: (c) => (
        <>
          <span data-connection-name className="block min-w-24 break-words text-label font-medium text-foreground max-sm:[overflow-wrap:anywhere]">
            {c.name}
          </span>
          <NarrowUse connection={c} />
        </>
      ),
    },
    {
      id: "service",
      header: "Service",
      className: "hidden sm:table-cell",
      sortable: true,
      sortValue: (c) => serviceTitle(services ?? [], c.service),
      cell: (c) => (
        <span className="flex min-w-36 flex-col text-muted-foreground">
          <span>{serviceTitle(services ?? [], c.service)}</span>
          {hostOf(c.base_url) ? <span className="break-all text-caption">{hostOf(c.base_url)}</span> : null}
        </span>
      ),
    },
    {
      id: "status",
      header: "Status",
      cell: (connection) => {
        const state = checks[connection.id];
        const stored = connection.last_status === "error" ? checkText(connection.last_error_code) : null;
        return (
          <span className="flex min-w-24 max-w-40 flex-col items-start gap-0.5 [&_time]:whitespace-normal">
            <StatusChip connection={connection} />
            <span className="text-caption text-muted-foreground">
              {connection.last_checked_at ? <>Checked <DateTime iso={connection.last_checked_at} /></> : "Never checked"}
              {stored ? ` · ${stored}` : ""}
            </span>
            {state?.busy ? <span className="text-caption text-muted-foreground" role="status">Checking…</span> : null}
            {state?.result || state?.error ? (
              <span role="status" data-testid="connection-check" className={`text-label ${state.result?.ok ? "text-success-text" : "text-destructive-text"}`}>
                {state.error ?? (state.result ? resultText(state.result) : "")}
              </span>
            ) : null}
          </span>
        );
      },
    },
    { id: "used", header: "Used by", className: "hidden sm:table-cell", sortable: true, sortValue: (c) => c.used_by?.length ?? 0, cell: (c) => <UsedBy connection={c} sourceBases={sourceBases} /> },
    {
      id: "last-used",
      header: "Last used",
      headerClassName: "whitespace-nowrap",
      className: "hidden sm:table-cell",
      sortable: true,
      sortValue: (c) => c.last_used_at,
      cell: (c) => <span className="text-caption text-muted-foreground [&_time]:whitespace-normal">{c.last_used_at ? <DateTime iso={c.last_used_at} /> : "Never"}</span>,
    },
    ...(manages
      ? [{
          id: "actions",
          header: <span className="sr-only">Actions</span>,
          align: "end",
          // The row's menu stays in reach while a narrow screen scrolls the table.
          className: "sticky right-0 bg-surface",
          cell: (connection) => (
            <RowMenu name={connection.name}>
              <DropdownMenuItem aria-label={`Check ${connection.name}`} disabled={checks[connection.id]?.busy} onSelect={() => void check(connection)}>Check</DropdownMenuItem>
              <DropdownMenuItem aria-label={`Edit ${connection.name}`} onSelect={() => setSheet({ editing: connection })}>Edit</DropdownMenuItem>
              <DropdownMenuItem aria-label={`${connection.enabled ? "Disable" : "Enable"} ${connection.name}`} onSelect={() => void toggle(connection)}>
                {connection.enabled ? "Disable" : "Enable"}
              </DropdownMenuItem>
              <DropdownMenuItem destructive aria-label={`Delete ${connection.name}`} onSelect={() => { setDeleteError(null); setDeleting(connection); }}>Delete</DropdownMenuItem>
            </RowMenu>
          ),
        } satisfies DataListColumn<Connection>]
      : []),
  ];

  const loaded = connections !== null && services !== null;
  return (
    <section id="connections" aria-labelledby="settings-connections" data-testid="settings-connections" className="flex min-w-0 scroll-mt-4 flex-col gap-3 rounded-lg border border-border p-4">
      <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
        <div className="flex min-w-0 flex-1 basis-48 flex-col gap-1">
          <h2 id="settings-connections" ref={headingRef} tabIndex={-1} className="text-title font-semibold text-foreground outline-none">Connections</h2>
          <p className="text-label text-muted-foreground">
            Outside services that workflows, agents and knowledge sources call by name. A connection stores the names of secrets, never their values.
          </p>
        </div>
        {manages ? <Button variant="primary" size="sm" disabled={!loaded} onClick={() => setSheet({ editing: null })}><Plus strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />Add connection</Button> : null}
      </div>
      <DataList<Connection>
        label="Connections"
        testId="connections-list"
        rows={connections ?? []}
        columns={columns}
        getRowId={(connection) => connection.id}
        getRowProps={(connection) => ({ "data-connection": connection.id })}
        initialQuery={linked}
        searchPlaceholder={(connections ?? []).length > 0 && !loadError ? "Search by name or service" : undefined}
        searchLabel="Search connections"
        filterRow={(connection, query) => {
          const q = query.toLowerCase();
          return [connection.name, connection.service, serviceTitle(services ?? [], connection.service)].some((text) => text.toLowerCase().includes(q));
        }}
        noMatchText="No connection matches the search."
        loading={!loaded && !loadError}
        error={loadError}
        errorTestId="connections-error"
        onRetry={() => void load()}
        empty={{ title: "No connections yet.", testId: "connections-empty" }}
      />
      {manages ? null : <PermissionNotice kind="tenant" id={null} actions={CONNECTION_ACTIONS} />}
      <ConflictNotice state={toggleConflict} onReload={() => void load()} />
      <p role="status" data-testid="connections-status" className="text-label text-muted-foreground empty:-mt-3">{status}</p>
      {sheet && loaded ? <ConnectionForm editing={sheet.editing} services={services} connections={connections} onClose={() => setSheet(null)} onSaved={() => void load()} /> : null}
      {deleting ? (
        <ConfirmDialog
          title={`Delete ${deleting.name}?`}
          description="Workflow steps, agents and knowledge sources can no longer use this connection, and access given to it is removed. Its secrets stay. This cannot be undone."
          confirmLabel="Delete"
          destructive
          busy={deleteBusy}
          error={
            deleteError ? (
              <span className="block space-y-1">
                <span className="block">{deleteError.text}</span>
                {deleteError.users.length > 0 ? <ConnectionUsers users={deleteError.users} sourceBases={sourceBases} label="In use by" /> : null}
              </span>
            ) : null
          }
          onConfirm={() => void remove(deleting)}
          onCancel={() => setDeleting(null)}
          fallbackFocus={() => headingRef.current}
        />
      ) : null}
    </section>
  );
}
