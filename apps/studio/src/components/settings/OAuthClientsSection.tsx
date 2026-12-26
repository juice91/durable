"use client";

import React, { useCallback, useEffect, useId, useRef, useState } from "react";
import { Check, Copy, Eye, EyeOff, Plus } from "lucide-react";
import { ApiError } from "@/lib/api";
import { copyText } from "@/lib/clipboard";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import {
  AUTH_METHOD_LABELS,
  clientsHidden,
  createOAuthClient,
  deleteOAuthClient,
  listOAuthClients,
  parseRedirectUris,
  setOAuthClientEnabled,
  withoutClientSecret,
  type ClientAuthMethod,
  type ClientScope,
  type OAuthClient,
  type OAuthClientCreated,
} from "@/lib/oauthClients";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { DataList, type DataListColumn } from "@/components/shared/DataList";
import { RowMenu } from "@/components/shared/RowMenu";
import { DropdownMenuItem } from "@/components/ui/DropdownMenu";
import { Badge } from "@/components/ui/Badge";
import { DateTime } from "@/components/shared/DateTime";
import { Button } from "@/components/ui/Button";
import { CopyButton } from "@/components/ui/CopyButton";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/Dialog";
import { toast } from "@/components/ui/Toaster";
import { EditOAuthClientDialog } from "./EditOAuthClientDialog";
import { alertClass, fieldClass, hintClass, labelClass, ScopeCheckboxes } from "./oauthClientFields";

/**
 * Whether the API lets this person manage the platform's OAuth clients (a listed platform client admin who is also a tenant
 * admin). `undefined` while unknown; `false` on a 403 (not allowed) or 404 (MCP OAuth is off), or when the list cannot be read.
 * The Settings tab is shown only on `true`.
 */
export function useOAuthClientsAllowed(): boolean | undefined {
  const [allowed, setAllowed] = useState<boolean | undefined>(undefined);
  useEffect(() => {
    let live = true;
    listOAuthClients().then(
      () => live && setAllowed(true),
      () => live && setAllowed(false),
    );
    return () => {
      live = false;
    };
  }, []);
  return allowed;
}

/** The new client's secret: masked by default, a Show toggle, a Copy button; the value is never put anywhere else. */
function SecretOnce({ secret }: { secret: string }) {
  const id = useId();
  const [shown, setShown] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const Icon = status === "Secret copied" ? Check : Copy;
  const copy = async () => setStatus((await copyText(secret)) ? "Secret copied" : "Copying is not available here; show the secret, select it and copy it.");
  return (
    <div className="flex min-w-0 flex-col gap-1.5" data-testid="oauth-client-secret">
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
        <label id={`${id}-label`} htmlFor={`${id}-input`} className={labelClass}>Client secret</label>
        <div className="flex gap-2">
          <Button variant="secondary" size="sm" onClick={() => setShown((v) => !v)} aria-pressed={shown} data-testid="oauth-client-secret-toggle">
            {shown ? <EyeOff strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" /> : <Eye strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />}
            {shown ? "Hide" : "Show"}
          </Button>
          <Button variant="secondary" size="sm" onClick={() => void copy()} data-copy-button="" data-testid="oauth-client-secret-copy">
            <Icon strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />
            Copy
          </Button>
        </div>
      </div>
      <input
        id={`${id}-input`}
        readOnly
        type={shown ? "text" : "password"}
        value={secret}
        autoComplete="off"
        onFocus={(event) => event.currentTarget.select()}
        className="w-full min-w-0 rounded-md border border-input bg-surface px-3 py-1.5 font-mono text-caption text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring"
      />
      <p role="status" className="min-h-4 text-caption text-muted-foreground">{status}</p>
    </div>
  );
}

interface CreateProps {
  onCreated: (client: OAuthClient) => void;
  onClose: () => void;
}

/**
 * "Register a client": its name, its exact redirect URIs, how it authenticates and the scopes it may ask for. A
 * confidential client's secret is shown once, in this dialog; closing the dialog drops it and nothing can show it again.
 * Mounted while open.
 */
function CreateClientDialog({ onCreated, onClose }: CreateProps) {
  const id = useId();
  const [name, setName] = useState("");
  const [uris, setUris] = useState("");
  const [method, setMethod] = useState<ClientAuthMethod>("none");
  const [scopes, setScopes] = useState<ClientScope[]>(["architect"]);
  const [loopback, setLoopback] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Only here, only while the dialog is open.
  const [created, setCreated] = useState<OAuthClientCreated | null>(null);
  const doneRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (created) doneRef.current?.querySelector<HTMLElement>("[data-copy-button], [data-done]")?.focus();
  }, [created]);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (saving) return;
    const redirectUris = parseRedirectUris(uris);
    if (!name.trim()) return setError("Give the client a name.");
    if (redirectUris.length === 0) return setError("Give at least one redirect URI.");
    if (scopes.length === 0) return setError("Pick at least one scope.");
    setSaving(true);
    setError(null);
    try {
      const result = await createOAuthClient({ name: name.trim(), redirect_uris: redirectUris, auth_method: method, allowed_scopes: scopes, loopback_allowed: loopback });
      setCreated(result);
      onCreated(withoutClientSecret(result));
    } catch (reason: unknown) {
      setError(reason instanceof Error && reason.message ? reason.message : "The client could not be registered");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !saving) onClose(); }}>
      <DialogContent data-testid="oauth-client-dialog">
        {created ? (
          <>
            <DialogHeader>
              <DialogTitle>{created.name} is registered</DialogTitle>
              <DialogDescription data-testid="oauth-client-once">
                {created.client_secret
                  ? "You won't see the client secret again. Copy it now and give it to the chat product; if you lose it, register the client again."
                  : "This is a public client: it has no secret. Give the chat product the client id below."}
              </DialogDescription>
            </DialogHeader>
            <div ref={doneRef} className="flex min-w-0 flex-col gap-3">
              <div className="flex min-w-0 flex-col gap-1">
                <span className={labelClass}>Client id</span>
                <span className="flex min-w-0 items-center gap-1">
                  <code className="min-w-0 break-all font-mono text-caption text-foreground" data-testid="oauth-client-new-id">{created.id}</code>
                  <CopyButton text={created.id} label="client id" />
                </span>
              </div>
              {created.client_secret ? <SecretOnce secret={created.client_secret} /> : null}
            </div>
            <DialogFooter>
              <Button variant="primary" onClick={onClose} data-done="" data-testid="oauth-client-done">Done</Button>
            </DialogFooter>
          </>
        ) : (
          <>
            <DialogHeader>
              <DialogTitle>Register an OAuth client</DialogTitle>
              <DialogDescription>A chat product that may connect people to this platform. Clients belong to the platform, not to one tenant.</DialogDescription>
            </DialogHeader>
            <form onSubmit={(event) => void submit(event)} aria-label="Register an OAuth client" className="min-w-0 space-y-4" data-testid="oauth-client-form">
              <div className="space-y-1">
                <label htmlFor={`${id}-name`} className={labelClass}>Name</label>
                <input id={`${id}-name`} data-testid="oauth-client-name" value={name} maxLength={80} required onChange={(e) => setName(e.target.value)} className={fieldClass} placeholder="ChatGPT" />
                <p className={hintClass}>People see this name when they approve a connection.</p>
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-uris`} className={labelClass}>Redirect URIs</label>
                <textarea id={`${id}-uris`} data-testid="oauth-client-uris" rows={3} value={uris} onChange={(e) => setUris(e.target.value)} className={fieldClass} placeholder="https://chat.example.com/callback" />
                <p className={hintClass}>One per line, exact, https. The chat product is sent back only to these.</p>
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-method`} className={labelClass}>Authentication</label>
                <select id={`${id}-method`} data-testid="oauth-client-method" value={method} onChange={(e) => setMethod(e.target.value as ClientAuthMethod)} className={fieldClass}>
                  {(Object.keys(AUTH_METHOD_LABELS) as ClientAuthMethod[]).map((m) => (
                    <option key={m} value={m}>{AUTH_METHOD_LABELS[m]}</option>
                  ))}
                </select>
              </div>
              <fieldset className="min-w-0 space-y-1" data-testid="oauth-client-scopes">
                <legend className={labelClass}>Scopes it may ask for</legend>
                <ScopeCheckboxes selected={scopes} onChange={setScopes} />
              </fieldset>
              <label className="flex min-w-0 items-center gap-2 text-label text-foreground">
                <input type="checkbox" checked={loopback} onChange={(e) => setLoopback(e.target.checked)} data-testid="oauth-client-loopback" />
                Allow http redirects to localhost (desktop clients)
              </label>
              {error ? <p role="alert" className={alertClass} data-testid="oauth-client-error">{error}</p> : null}
              <DialogFooter>
                <Button variant="secondary" onClick={onClose} disabled={saving}>Cancel</Button>
                <Button type="submit" variant="primary" disabled={saving} data-testid="oauth-client-submit">{saving ? "Registering…" : "Register client"}</Button>
              </DialogFooter>
            </form>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}

/** The search matches what the row shows: name, client id, redirect URIs, scopes and authentication. */
function matchesClient(client: OAuthClient, query: string): boolean {
  const q = query.toLowerCase();
  const shown = [client.name, client.id, client.redirect_uris.join(", "), client.allowed_scopes.join(", "), AUTH_METHOD_LABELS[client.token_endpoint_auth_method] ?? client.token_endpoint_auth_method];
  return shown.some((text) => text.toLowerCase().includes(q));
}

/**
 * Settings → OAuth clients (platform client admins only): the chat products registered to connect people to this platform.
 * Register one (a confidential client's secret is shown once), edit it, enable or disable it, delete it. Disabling stops
 * every connection of the client at its next request; deleting ends them for good. The Settings tab is hidden unless the
 * API lets the person in.
 */
export function OAuthClientsSection() {
  const [clients, setClients] = useState<OAuthClient[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [disabling, setDisabling] = useState<OAuthClient | null>(null);
  const [editing, setEditing] = useState<OAuthClient | null>(null);
  const [deleting, setDeleting] = useState<OAuthClient | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const doneRef = useRef(false);
  const seq = useRef(0);

  const load = useCallback(async () => {
    const mine = ++seq.current;
    try {
      const listed = await listOAuthClients();
      if (mine !== seq.current) return;
      setClients(listed);
      setLoadError(null);
    } catch (reason: unknown) {
      if (mine !== seq.current) return;
      setLoadError(clientsHidden(reason) ? "You are not allowed to manage OAuth clients, or MCP OAuth is not enabled on this platform." : reason instanceof Error && reason.message ? reason.message : "Could not load the OAuth clients");
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  /** Change the list from an answer just received: a list still being read is older and is dropped. */
  const apply = (change: (current: OAuthClient[]) => OAuthClient[]) => {
    seq.current += 1;
    setClients((current) => change(current ?? []));
  };
  const replace = (updated: OAuthClient) => apply((current) => current.map((c) => (c.id === updated.id ? updated : c)));
  const gone = (client: OAuthClient) => {
    setStatus(`${client.name} no longer exists.`);
    void load();
  };

  const remove = async (client: OAuthClient) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await deleteOAuthClient(client.id);
      doneRef.current = true;
      setDeleting(null);
      apply((current) => current.filter((c) => c.id !== client.id));
      setStatus(`${client.name} is deleted. Its connections have ended.`);
      toast.success("Client deleted");
    } catch (reason: unknown) {
      if (reason instanceof ApiError && reason.status === 404) {
        doneRef.current = true;
        setDeleting(null);
        gone(client);
      } else {
        setError(reason instanceof Error && reason.message ? reason.message : "The client could not be deleted");
      }
    } finally {
      setBusy(false);
    }
  };

  const setEnabled = async (client: OAuthClient, enabled: boolean) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      const updated = await setOAuthClientEnabled(client.id, enabled);
      doneRef.current = true;
      setDisabling(null);
      replace(updated);
      setStatus(enabled ? `${client.name} is enabled: people can connect it again.` : `${client.name} is disabled. Every connection of it stops at the next request.`);
      toast.success(enabled ? "Client enabled" : "Client disabled");
    } catch (reason: unknown) {
      const message = reason instanceof Error && reason.message ? reason.message : "The client could not be changed";
      if (reason instanceof ApiError && reason.status === 404) {
        doneRef.current = true;
        setDisabling(null);
        gone(client);
      } else if (enabled) {
        setStatus(message);
        toast.error(message);
      } else {
        setError(message);
      }
    } finally {
      setBusy(false);
    }
  };

  const columns: DataListColumn<OAuthClient>[] = [
    {
      id: "name",
      header: "Name",
      sortable: true,
      sortValue: (client) => client.name,
      cell: (client) => (
        <span className="flex min-w-36 flex-col gap-0.5">
          <span className="break-words text-label font-medium text-foreground">{client.name}</span>
          <span className="flex min-w-0 items-center gap-1 text-caption text-muted-foreground">
            <span className="min-w-0 break-all font-mono" data-testid="oauth-client-id">{client.id}</span>
            <CopyButton text={client.id} label="client id" />
          </span>
          <span className="text-caption text-muted-foreground">{AUTH_METHOD_LABELS[client.token_endpoint_auth_method] ?? client.token_endpoint_auth_method}</span>
        </span>
      ),
    },
    { id: "status", header: "Status", sortable: true, sortValue: (client) => (client.enabled ? "Enabled" : "Disabled"), cell: (client) => <Badge variant={client.enabled ? "success" : "neutral"} data-testid="oauth-client-status">{client.enabled ? "Enabled" : "Disabled"}</Badge> },
    { id: "uris", header: "Redirect URIs", cell: (client) => <span className="block min-w-32 break-all font-mono text-caption">{client.redirect_uris.join(", ")}</span> },
    { id: "scopes", header: "Scopes", cell: (client) => client.allowed_scopes.join(", ") },
    { id: "registered", header: "Registered", sortable: true, sortValue: (client) => client.created_at, cell: (client) => <DateTime iso={client.created_at} /> },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "end",
      cell: (client) => (
        <RowMenu name={client.name}>
          <DropdownMenuItem disabled={busy} onSelect={() => setEditing(client)} aria-label={`Edit ${client.name}`} data-testid="oauth-client-edit">Edit</DropdownMenuItem>
          {client.enabled ? (
            <DropdownMenuItem
              disabled={busy}
              onSelect={() => {
                setError(null);
                doneRef.current = false;
                setDisabling(client);
              }}
              aria-label={`Disable ${client.name}`}
              data-testid="oauth-client-disable"
            >
              Disable
            </DropdownMenuItem>
          ) : (
            <DropdownMenuItem disabled={busy} onSelect={() => void setEnabled(client, true)} aria-label={`Enable ${client.name}`} data-testid="oauth-client-enable">Enable</DropdownMenuItem>
          )}
          <DropdownMenuItem
            destructive
            disabled={busy}
            onSelect={() => {
              setError(null);
              doneRef.current = false;
              setDeleting(client);
              void load();
            }}
            aria-label={`Delete ${client.name}`}
            data-testid="oauth-client-delete"
          >
            Delete
          </DropdownMenuItem>
        </RowMenu>
      ),
    },
  ];

  // The count the delete dialog states is the one read when it opened.
  const toEnd = deleting ? (clients?.find((c) => c.id === deleting.id)?.active_connections ?? deleting.active_connections) : 0;

  return (
    <section id="oauth-clients" aria-labelledby="settings-oauth-clients" data-testid="settings-oauth-clients" className="flex min-w-0 scroll-mt-4 flex-col gap-3 rounded-lg border border-border p-4">
      <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
        <div className="flex min-w-0 flex-1 flex-col gap-1">
          <h2 id="settings-oauth-clients" ref={headingRef} tabIndex={-1} className="text-title font-semibold text-foreground outline-none">OAuth clients</h2>
          <p className="text-label text-muted-foreground">
            The chat products registered to connect people to this platform over OAuth. They belong to the platform, not to one tenant. Disabling one stops every connection it holds at the next request.
          </p>
        </div>
        <Button variant="primary" size="sm" onClick={() => setCreating(true)} data-testid="oauth-client-create">
          <Plus strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />
          Register client
        </Button>
      </div>
      <DataList<OAuthClient>
        label="OAuth clients"
        testId="oauth-clients-list"
        rows={clients ?? []}
        columns={columns}
        getRowId={(client) => client.id}
        getRowTestId={() => "oauth-client-row"}
        getRowProps={(client) => ({ "data-client": client.id })}
        searchPlaceholder={(clients ?? []).length > 0 && !loadError ? "Search by name, client id, URI or scope" : undefined}
        searchLabel="Search OAuth clients"
        filterRow={matchesClient}
        noMatchText="No client matches the search."
        loading={clients === null && !loadError}
        error={loadError}
        errorTestId="oauth-clients-error"
        onRetry={() => void load()}
        empty={{ title: "No client is registered yet.", testId: "oauth-clients-empty" }}
      />
      <p role="status" className="text-label text-muted-foreground empty:-mt-3" data-testid="oauth-clients-status">{status}</p>
      {creating ? (
        <CreateClientDialog
          onCreated={(client) => {
            setClients((current) => [client, ...(current ?? []).filter((c) => c.id !== client.id)]);
            setStatus(`${client.name} is registered.`);
            void load();
          }}
          onClose={() => setCreating(false)}
        />
      ) : null}
      {editing ? (
        <EditOAuthClientDialog
          client={editing}
          onSaved={(updated) => {
            setEditing(null);
            replace(updated);
            setStatus(`${updated.name} is saved.`);
            toast.success("Client saved");
          }}
          onGone={() => {
            setEditing(null);
            gone(editing);
          }}
          onClose={() => setEditing(null)}
        />
      ) : null}
      {deleting ? (
        <ConfirmDialog
          title={`Delete ${deleting.name}?`}
          description={
            <>
              <p data-testid="oauth-client-delete-count">
                {toEnd === 0 ? "It has no active connection." : `This ends ${toEnd} active ${toEnd === 1 ? "connection" : "connections"} of this client, in every tenant, at the next request.`}
                {" "}The client is removed and its client id stops working. This cannot be undone.
              </p>
              <p className="mt-2">To stop it for a while, disable it instead: you can enable it again.</p>
            </>
          }
          confirmLabel="Delete"
          destructive
          busy={busy}
          error={error}
          onConfirm={() => void remove(deleting)}
          onCancel={() => setDeleting(null)}
          fallbackFocus={() => headingRef.current}
          skipOpenerReturn={() => doneRef.current}
        />
      ) : null}
      {disabling ? (
        <ConfirmDialog
          title={`Disable ${disabling.name}?`}
          description="Every connection this client holds, in every tenant, stops at its next request, and nobody can connect it until you enable it again. Runs it already started keep going."
          confirmLabel="Disable"
          destructive
          busy={busy}
          error={error}
          onConfirm={() => void setEnabled(disabling, false)}
          onCancel={() => setDisabling(null)}
          fallbackFocus={() => headingRef.current}
          skipOpenerReturn={() => doneRef.current}
        />
      ) : null}
    </section>
  );
}
