"use client";

import React, { useCallback, useEffect, useState } from "react";
import { PermissionNotice } from "@/components/access/PermissionNotice";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { CopyableText } from "@/components/ui/CopyableText";
import { Select } from "@/components/ui/Select";
import {
  AccountsError,
  addApp,
  listApps,
  listDirectory,
  listProviderSetup,
  putOAuthClient,
  removeApp,
  updateApp,
  type App,
  type DirectoryEntry,
  type ProviderSetup,
} from "@/lib/connectedAccounts";
import { useCan } from "@/lib/permissions";
import { listSecrets } from "@/lib/secrets";
import { SecretPicker } from "./SecretPicker";

const inputClass = "w-full rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";
const MANAGE_ACTIONS = ["manage_connections"] as const;
const CONFIRM_CLIENT = "client_change_confirm_required";

function errorText(reason: unknown, fallback: string): string {
  return reason instanceof Error && reason.message ? reason.message : fallback;
}

/** One provider's OAuth client: the address to register there, the client id and the secret by stored name. */
function ProviderCard({ setup, secrets, onSecretCreated, onSaved }: { setup: ProviderSetup; secrets: string[]; onSecretCreated: () => void; onSaved: () => void }) {
  const stored = setup.client;
  const [clientId, setClientId] = useState(stored?.client_id ?? "");
  const [secretName, setSecretName] = useState(stored?.client_secret_ref.replace(/^secret:/, "") ?? "");
  const [capabilities, setCapabilities] = useState<string[]>(stored?.capabilities ?? setup.capabilities.map((c) => c.id));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<string | null>(null);
  const id = `oauth-${setup.provider}`;
  const valid = clientId.trim() !== "" && secretName !== "" && capabilities.length > 0;

  const save = async (confirmNewClient: boolean) => {
    if (busy || !valid) return;
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      await putOAuthClient(setup.provider, { client_id: clientId, secretName, capabilities, confirmNewClient });
      setConfirm(null);
      setStatus(`${setup.title} setup saved.`);
      onSaved();
    } catch (reason: unknown) {
      if (reason instanceof AccountsError && reason.code === CONFIRM_CLIENT) setConfirm(reason.message);
      else {
        setConfirm(null);
        setError(errorText(reason, "The setup could not be saved"));
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <form
      aria-labelledby={`${id}-title`}
      className="flex min-w-0 flex-col gap-3 rounded-md border border-border p-3"
      onSubmit={(event) => {
        event.preventDefault();
        void save(false);
      }}
    >
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <h3 id={`${id}-title`} className="text-label font-semibold text-foreground">{setup.title}</h3>
        <Badge variant={stored && !stored.broken_code ? "success" : "outline"}>{stored ? "Set up" : "Not set up"}</Badge>
      </div>
      {stored?.broken_code ? (
        <p role="alert" className="text-label text-destructive-text">The provider refused this client. Check the client ID and secret, then save again.</p>
      ) : null}
      <div className="space-y-1">
        <p className="text-sm font-medium text-foreground">Redirect URI to register at {setup.title}</p>
        {setup.redirect_uri ? (
          <CopyableText alwaysShow label="redirect URI">
            <span className="block break-all pr-8 font-mono text-label text-foreground">{setup.redirect_uri}</span>
          </CopyableText>
        ) : (
          <p className="text-label text-muted-foreground">The server has no public address yet (EAP_EXTERNAL_BASE_URL).</p>
        )}
      </div>
      <div className="space-y-1">
        <label htmlFor={`${id}-client`} className="block text-sm font-medium text-foreground">Client ID</label>
        <input id={`${id}-client`} value={clientId} onChange={(e) => setClientId(e.target.value)} autoComplete="off" spellCheck={false} maxLength={500} className={`${inputClass} font-mono`} />
      </div>
      <SecretPicker label="Client secret" names={secrets} value={secretName} onChange={setSecretName} onCreated={onSecretCreated} />
      <fieldset className="flex min-w-0 flex-col gap-1">
        <legend className="text-sm font-medium text-foreground">What people may be asked to allow</legend>
        {setup.capabilities.map((capability) => (
          <label key={capability.id} className="flex items-center gap-2 text-label text-foreground">
            <input
              type="checkbox"
              checked={capabilities.includes(capability.id)}
              onChange={(e) => setCapabilities((all) => (e.target.checked ? [...all, capability.id] : all.filter((c) => c !== capability.id)))}
            />
            {capability.title}
          </label>
        ))}
      </fieldset>
      {error ? <p role="alert" className="text-label text-destructive-text">{error}</p> : null}
      <div className="flex flex-wrap items-center gap-2">
        <Button type="submit" variant="primary" size="sm" disabled={busy || !valid}>Save {setup.title} setup</Button>
        <p role="status" className="text-label text-muted-foreground">{status}</p>
      </div>
      {confirm ? (
        <ConfirmDialog
          title="Change the OAuth client?"
          description={confirm}
          confirmLabel="Change the client"
          destructive
          busy={busy}
          onConfirm={() => void save(true)}
          onCancel={() => setConfirm(null)}
        />
      ) : null}
    </form>
  );
}

/** Settings → Apps: the integrations of the organisation and each provider's OAuth client (admins). */
export function AppsSection() {
  const manages = useCan("tenant", null, "manage_connections");
  const [apps, setApps] = useState<App[] | null>(null);
  const [directory, setDirectory] = useState<DirectoryEntry[]>([]);
  const [providers, setProviders] = useState<ProviderSetup[]>([]);
  const [secrets, setSecrets] = useState<string[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [removing, setRemoving] = useState<App | null>(null);

  const load = useCallback(async () => {
    try {
      const [listed, entries, setup] = await Promise.all([
        listApps(),
        manages ? listDirectory() : Promise.resolve([]),
        manages ? listProviderSetup() : Promise.resolve([]),
      ]);
      setApps(listed);
      setDirectory(entries);
      setProviders(setup);
      setLoadError(null);
    } catch (reason: unknown) {
      setLoadError(errorText(reason, "Could not load apps"));
    }
  }, [manages]);
  const loadSecrets = useCallback(() => {
    listSecrets().then(
      (items) => setSecrets(items.map((item) => item.name)),
      () => undefined,
    );
  }, []);
  useEffect(() => {
    void load();
  }, [load]);
  useEffect(() => {
    if (manages) loadSecrets();
  }, [manages, loadSecrets]);

  const run = async (action: () => Promise<unknown>, done: string, fallback: string) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      await action();
      setRemoving(null);
      setStatus(done);
      await load();
    } catch (reason: unknown) {
      setRemoving(null);
      setError(errorText(reason, fallback));
    } finally {
      setBusy(false);
    }
  };

  const addable = directory.filter((entry) => !apps?.some((app) => app.slug === entry.id));

  return (
    <section aria-labelledby="settings-apps-title" data-testid="settings-apps" className="flex min-w-0 flex-col gap-3 rounded-lg border border-border p-4">
      <div className="flex min-w-0 flex-col gap-1">
        <h2 id="settings-apps-title" className="text-title font-semibold text-foreground">Apps</h2>
        <p className="text-label text-muted-foreground">
          Integrations people can connect their own accounts to. Nobody can connect until a provider&apos;s OAuth client is set up here.
        </p>
      </div>
      {loadError ? (
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <p role="alert" className="text-label text-destructive-text">{loadError}</p>
          <Button variant="secondary" size="sm" onClick={() => void load()}>Retry</Button>
        </div>
      ) : apps === null ? (
        <p className="text-label text-muted-foreground">Loading apps…</p>
      ) : (
        <>
          {providers.map((setup) => (
            <ProviderCard key={`${setup.provider}:${setup.client?.revision ?? 0}`} setup={setup} secrets={secrets} onSecretCreated={loadSecrets} onSaved={() => void load()} />
          ))}
          {apps.length === 0 ? <p data-testid="apps-empty" className="text-label text-muted-foreground">No apps added yet.</p> : (
            <ul aria-label="Added apps" className="min-w-0">
              {apps.map((app) => (
                <li key={app.slug} data-app={app.slug} className="flex min-w-0 flex-wrap items-center justify-between gap-2 border-b border-border py-2 last:border-b-0">
                  <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <span className="flex min-w-0 flex-wrap items-center gap-2">
                      <span className="break-words text-label font-medium text-foreground">{app.title}</span>
                      <Badge variant={!app.enabled ? "neutral" : app.configured ? "success" : "outline"}>
                        {!app.enabled ? "Turned off" : app.configured ? "Ready" : "Needs provider setup"}
                      </Badge>
                    </span>
                    <span className="text-caption text-muted-foreground">{app.capabilities.map((c) => c.title).join(", ")}</span>
                  </div>
                  {manages ? (
                    <div className="flex flex-wrap items-center gap-1.5">
                      <label htmlFor={`bot-access-${app.slug}`} className="sr-only">Who may give {app.title} to a Bot</label>
                      <Select
                        id={`bot-access-${app.slug}`}
                        value={app.bot_access}
                        onValueChange={(value) => void run(() => updateApp(app.slug, { bot_access: value as App["bot_access"] }), `${app.title} saved.`, "The app could not be changed")}
                        className={inputClass}
                      >
                        <option value="admin">Admins give it to Bots</option>
                        <option value="any_owner">Bot owners give it to their Bots</option>
                      </Select>
                      <Button variant="secondary" size="sm" disabled={busy} aria-label={`${app.enabled ? "Turn off" : "Turn on"} ${app.title}`} onClick={() => void run(() => updateApp(app.slug, { enabled: !app.enabled }), `${app.title} turned ${app.enabled ? "off" : "on"}.`, "The app could not be changed")}>
                        {app.enabled ? "Turn off" : "Turn on"}
                      </Button>
                      <Button variant="secondary" size="sm" disabled={busy} aria-label={`Remove ${app.title}`} onClick={() => setRemoving(app)}>Remove</Button>
                    </div>
                  ) : null}
                </li>
              ))}
            </ul>
          )}
          {manages && addable.length > 0 ? (
            <div className="flex min-w-0 flex-col gap-2">
              <h3 className="text-label font-semibold text-foreground">App directory</h3>
              <ul aria-label="App directory" className="min-w-0">
                {addable.map((entry) => (
                  <li key={entry.id} className="flex min-w-0 flex-wrap items-center justify-between gap-2 py-1.5">
                    <div className="flex min-w-0 flex-1 flex-col">
                      <span className="text-label text-foreground">{entry.title}</span>
                      <span className="text-caption text-muted-foreground">{entry.summary}</span>
                    </div>
                    <Button variant="secondary" size="sm" disabled={busy} aria-label={`Add ${entry.title}`} onClick={() => void run(() => addApp(entry.id), `${entry.title} added.`, "The app could not be added")}>Add</Button>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </>
      )}
      {manages ? null : <PermissionNotice kind="tenant" id={null} actions={MANAGE_ACTIONS} />}
      {error ? <p role="alert" className="text-label text-destructive-text">{error}</p> : null}
      <p role="status" data-testid="apps-status" className="min-h-5 text-label text-muted-foreground">{status}</p>
      {removing ? (
        <ConfirmDialog
          title={`Remove ${removing.title}?`}
          description="Everybody's connection to this app ends. Accounts no other app uses are disconnected at the provider."
          confirmLabel="Remove"
          destructive
          busy={busy}
          onConfirm={() => void run(() => removeApp(removing.slug), `${removing.title} removed.`, "The app could not be removed")}
          onCancel={() => setRemoving(null)}
        />
      ) : null}
    </section>
  );
}
