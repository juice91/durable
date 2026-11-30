"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { formatWhen } from "@/components/knowledge/knowledgeUi";
import {
  ACCOUNT_CODE_TEXT,
  checkAccount,
  completeConnect,
  connectApp,
  disconnectAccount,
  disconnectApp,
  disconnectPreview,
  listApps,
  listMyConnections,
  makeDefaultAccount,
  openProvider,
  takeLanding,
  type Account,
  type App,
  type Connection,
  type Disconnected,
  type Landing,
} from "@/lib/connectedAccounts";

function errorText(reason: unknown, fallback: string): string {
  return reason instanceof Error && reason.message ? reason.message : fallback;
}

function AppStatus({ app, accounts }: { app: App; accounts: Account[] }) {
  if (!app.enabled) return <Badge variant="neutral">Turned off</Badge>;
  if (accounts.some((a) => a.status === "needs_reauth")) return <Badge variant="warning">Needs reconnect</Badge>;
  if (accounts.length > 0) return <Badge variant="success">Connected</Badge>;
  return <Badge variant="outline">{app.configured ? "Not connected" : "Not set up"}</Badge>;
}

interface Ending {
  app: App;
  /** One account, or the app with every account on it. */
  account: Account | null;
  alsoEnds: string[];
}

function endedText(result: Disconnected): string {
  return result.revocation_pending
    ? "Disconnected. The provider could not be told yet; it is tried again for a day. You can also remove access in your account there."
    : "Disconnected.";
}

/**
 * Settings → Connected accounts: the signed-in person's own connections, one row per app. A sign-in leaves for the
 * provider and comes back here with a one-time ticket, which is completed at once.
 */
export function ConnectedAccountsSection() {
  const [apps, setApps] = useState<App[] | null>(null);
  const [connections, setConnections] = useState<Connection[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [ending, setEnding] = useState<Ending | null>(null);
  const [endError, setEndError] = useState<string | null>(null);
  const landing = useRef<Landing | null | undefined>(undefined);

  const load = useCallback(async () => {
    try {
      const [listed, mine] = await Promise.all([listApps(), listMyConnections()]);
      setApps(listed);
      setConnections(mine);
      setLoadError(null);
    } catch (reason: unknown) {
      setLoadError(errorText(reason, "Could not load connected accounts"));
    }
  }, []);

  useEffect(() => {
    // Read once per mount: the ticket works once, and an effect run twice must not spend it twice.
    if (landing.current !== undefined) return;
    landing.current = takeLanding(window);
    const back = landing.current;
    if (back === null) {
      void load();
      return;
    }
    if (back.kind === "failed") {
      setError("The sign-in was not finished. Nothing was connected.");
      void load();
      return;
    }
    completeConnect(back.flow, back.ticket)
      .then(async (done) => {
        const listed = await listApps().catch(() => []);
        setStatus(`${listed.find((a) => a.slug === done.app)?.title ?? done.app} is connected.`);
      })
      .catch((reason: unknown) => setError(errorText(reason, "The account could not be connected")))
      .finally(() => void load());
  }, [load]);

  const run = async (action: () => Promise<void>, fallback: string) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      await action();
    } catch (reason: unknown) {
      setError(errorText(reason, fallback));
    } finally {
      setBusy(false);
    }
  };

  const connect = (app: App, another = false) =>
    run(async () => openProvider((await connectApp(app.slug, another)).authorization_url), "The sign-in could not start");

  const check = (account: Account) =>
    run(async () => {
      const found = await checkAccount(account.id);
      setStatus(found.error_code ? ACCOUNT_CODE_TEXT[found.error_code] ?? `The check failed (${found.error_code}).` : "The connection works.");
      await load();
    }, "The check could not run");

  const makeDefault = (app: App, account: Account) =>
    run(async () => {
      await makeDefaultAccount(app.slug, account.id);
      await load();
    }, "The default could not be changed");

  const askToEnd = (app: App, account: Account | null) =>
    run(async () => {
      setEndError(null);
      const alsoEnds = account ? [] : (await disconnectPreview(app.slug)).also_ends;
      setEnding({ app, account, alsoEnds });
    }, "The disconnect could not start");

  const end = async (target: Ending) => {
    if (busy) return;
    setBusy(true);
    setEndError(null);
    try {
      const result = target.account ? await disconnectAccount(target.account.id) : await disconnectApp(target.app.slug, target.alsoEnds);
      setEnding(null);
      setStatus(endedText(result));
      await load();
    } catch (reason: unknown) {
      setEndError(errorText(reason, "It could not be disconnected"));
    } finally {
      setBusy(false);
    }
  };

  const titleOf = (slug: string) => apps?.find((a) => a.slug === slug)?.title ?? slug;
  const accountsOf = (app: App) => connections.find((c) => c.app === app.slug)?.accounts ?? [];

  return (
    <section aria-labelledby="settings-connected-accounts-title" data-testid="settings-connected-accounts" className="flex min-w-0 flex-col gap-3 rounded-lg border border-border p-4">
      <div className="flex min-w-0 flex-col gap-1">
        <h2 id="settings-connected-accounts-title" className="text-title font-semibold text-foreground">Connected accounts</h2>
        <p className="text-label text-muted-foreground">
          Your own accounts at the apps your organisation added. Only you see them. The platform keeps the access sealed and you can end it at any time.
        </p>
      </div>
      {error ? <p role="alert" data-testid="accounts-error" className="text-label text-destructive-text">{error}</p> : null}
      {loadError ? (
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <p role="alert" data-testid="accounts-load-error" className="text-label text-destructive-text">{loadError}</p>
          <Button variant="secondary" size="sm" onClick={() => void load()}>Retry</Button>
        </div>
      ) : apps === null ? (
        <p className="text-label text-muted-foreground">Loading apps…</p>
      ) : apps.length === 0 ? (
        <p data-testid="accounts-empty" className="text-label text-muted-foreground">No apps yet. An admin adds them under Settings, Apps.</p>
      ) : (
        <ul aria-label="Apps" className="min-w-0">
          {apps.map((app) => {
            const accounts = accountsOf(app);
            const usable = app.enabled && app.configured;
            const stale = accounts.some((a) => a.status === "needs_reauth");
            return (
              <li key={app.slug} data-app={app.slug} className="flex min-w-0 flex-col gap-2 border-b border-border py-3 last:border-b-0">
                <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
                  <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                      <h3 className="break-words text-label font-medium text-foreground">{app.title}</h3>
                      <AppStatus app={app} accounts={accounts} />
                    </div>
                    <p className="text-caption text-muted-foreground">{app.summary}</p>
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    {usable && (accounts.length === 0 || stale) ? (
                      <Button variant="primary" size="sm" disabled={busy} aria-label={`${stale ? "Reconnect" : "Connect"} ${app.title}`} onClick={() => void connect(app)}>
                        {stale ? "Reconnect" : "Connect"}
                      </Button>
                    ) : null}
                    {usable && accounts.length > 0 ? (
                      <Button variant="secondary" size="sm" disabled={busy} aria-label={`Add another ${app.title} account`} onClick={() => void connect(app, true)}>
                        Add another account
                      </Button>
                    ) : null}
                    {accounts.length > 0 ? (
                      <Button variant="secondary" size="sm" disabled={busy} aria-label={`Disconnect ${app.title}`} onClick={() => void askToEnd(app, null)}>
                        Disconnect
                      </Button>
                    ) : null}
                  </div>
                </div>
                {accounts.length > 0 ? (
                  <ul aria-label={`${app.title} accounts`} className="flex min-w-0 flex-col gap-2 rounded-md border border-border p-2">
                    {accounts.map((account) => {
                      const name = account.address ?? "this account";
                      return (
                        <li key={account.id} className="flex min-w-0 flex-wrap items-center justify-between gap-2">
                          <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                            <span className="flex min-w-0 flex-wrap items-center gap-2">
                              <span className="break-all text-label text-foreground">{account.address ?? "Account"}</span>
                              {account.is_default && accounts.length > 1 ? <Badge variant="neutral">Default</Badge> : null}
                              {account.status === "needs_reauth" ? <Badge variant="warning">Needs reconnect</Badge> : null}
                            </span>
                            <span className="text-caption text-muted-foreground">
                              {app.capabilities.filter((c) => account.capabilities.includes(c.id)).map((c) => c.title).join(", ") || "Nothing granted"}
                              {` · Connected ${formatWhen(account.connected_at)}`}
                            </span>
                          </div>
                          <span className="flex flex-wrap gap-1.5">
                            {!account.is_default ? (
                              <Button variant="ghost" size="sm" disabled={busy} aria-label={`Make ${name} the default`} onClick={() => void makeDefault(app, account)}>Make default</Button>
                            ) : null}
                            <Button variant="ghost" size="sm" disabled={busy} aria-label={`Check ${name}`} onClick={() => void check(account)}>Check</Button>
                            {accounts.length > 1 ? (
                              <Button variant="ghost" size="sm" disabled={busy} aria-label={`Remove ${name}`} onClick={() => void askToEnd(app, account)}>Remove</Button>
                            ) : null}
                          </span>
                        </li>
                      );
                    })}
                  </ul>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
      <p role="status" data-testid="accounts-status" className="min-h-5 text-label text-muted-foreground">{status}</p>
      {ending ? (
        <ConfirmDialog
          title={ending.account ? `Remove ${ending.account.address ?? "this account"}?` : `Disconnect ${ending.app.title}?`}
          description={
            ending.account
              ? "The provider is asked to end the access, and every app using this account loses it."
              : ending.alsoEnds.length > 0
                ? `The same sign-in is used by ${ending.alsoEnds.map(titleOf).join(", ")}, which is disconnected too. The provider is asked to end the access.`
                : "The provider is asked to end the access, and the platform deletes what it kept."
          }
          confirmLabel={ending.account ? "Remove" : "Disconnect"}
          destructive
          busy={busy}
          error={endError}
          onConfirm={() => void end(ending)}
          onCancel={() => setEnding(null)}
        />
      ) : null}
    </section>
  );
}
