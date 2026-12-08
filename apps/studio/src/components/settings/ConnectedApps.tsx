"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "@/lib/api";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { Button } from "@/components/ui/Button";
import { toast } from "@/components/ui/Toaster";
import { grantStatus, listMyGrants, revokeMyGrant, scopeText, type OAuthGrant } from "@/lib/oauthConsent";
import { routes } from "@/lib/routes";

const when = (iso: string | null) => {
  if (!iso) return "Never";
  const t = Date.parse(iso);
  return Number.isNaN(t) ? iso : new Date(t).toLocaleString();
};

type Load = { state: "loading" } | { state: "off" } | { state: "error"; message: string } | { state: "ready"; grants: OAuthGrant[] };

/**
 * Profile → Connected apps: the chat products (ChatGPT, Claude…) the signed-in person has connected to this workspace over
 * OAuth, what each may do in plain words, and a Disconnect that ends the connection at once. Only the person's own
 * connections are listed. While MCP OAuth is off on the platform the API answers 404 and the block says so.
 */
export function ConnectedApps() {
  const [load, setLoad] = useState<Load>({ state: "loading" });
  const [ending, setEnding] = useState<OAuthGrant | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  // Set when the dialog closes because the connection ended: the Disconnect button that opened it is about to go.
  const endedRef = useRef(false);
  // Only the newest list request may write: an older answer must not bring back a connection just ended.
  const seq = useRef(0);

  const refresh = useCallback(async () => {
    const mine = ++seq.current;
    try {
      const grants = await listMyGrants();
      if (mine === seq.current) setLoad({ state: "ready", grants });
    } catch (reason: unknown) {
      if (mine !== seq.current) return;
      if (reason instanceof ApiError && reason.status === 404) setLoad({ state: "off" });
      else setLoad({ state: "error", message: reason instanceof Error && reason.message ? reason.message : "Could not load your connected apps" });
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const disconnect = async (grant: OAuthGrant) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    const name = grant.client_name ?? "The app";
    try {
      await revokeMyGrant(grant.id);
      endedRef.current = true;
      setEnding(null);
      setStatus(`${name} is disconnected. Its next request is refused.`);
      toast.success("App disconnected");
      void refresh();
    } catch (reason: unknown) {
      if (reason instanceof ApiError && reason.status === 404) {
        endedRef.current = true;
        setEnding(null);
        setStatus(`${name} is no longer connected.`);
        void refresh();
      } else {
        setError(reason instanceof Error && reason.message ? reason.message : "The app could not be disconnected");
      }
    } finally {
      setBusy(false);
    }
  };

  const active = load.state === "ready" ? load.grants.filter((g) => grantStatus(g) === "active") : [];

  return (
    <section aria-labelledby="profile-connected-apps" data-testid="profile-connected-apps" className="flex min-w-0 flex-col gap-3 rounded-lg border border-border p-4">
      <div className="flex min-w-0 flex-col gap-1">
        <h2 id="profile-connected-apps" ref={headingRef} tabIndex={-1} className="text-title font-semibold text-foreground outline-none">
          Connected apps
        </h2>
        <p className="text-label text-muted-foreground">
          Chat products you signed in to this workspace, such as ChatGPT. Each acts only within the access listed here, and you can disconnect it at any time.
        </p>
      </div>
      {load.state === "loading" ? (
        <p role="status" className="text-label text-muted-foreground">Loading…</p>
      ) : load.state === "off" ? (
        <p data-testid="connected-apps-off" className="text-label text-muted-foreground">
          Connecting chat products is not enabled on this platform. An administrator has to turn it on first.
        </p>
      ) : load.state === "error" ? (
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <p role="alert" data-testid="connected-apps-error" className="text-label text-destructive-text">{load.message}</p>
          <Button variant="secondary" size="sm" onClick={() => void refresh()}>Retry</Button>
        </div>
      ) : active.length === 0 ? (
        <p data-testid="connected-apps-empty" className="text-label text-muted-foreground">
          No app is connected. A connected app is a chat product that talks to this workspace on your behalf. To connect one, add this
          platform in the product; it shows a short code, which you approve on the{" "}
          <a href={routes.connectApprove()} className="text-foreground underline underline-offset-4 hover:no-underline">Approve a connection</a> page.
        </p>
      ) : (
        <ul aria-label="Connected apps" data-testid="connected-apps-list" className="min-w-0">
          {active.map((grant) => (
            <li key={grant.id} data-testid="connected-app" data-grant={grant.id} className="flex min-w-0 flex-wrap items-start justify-between gap-x-4 gap-y-2 border-b border-border py-2.5 last:border-b-0">
              <div className="flex min-w-0 flex-1 flex-col gap-1">
                <span className="min-w-0 break-words text-label font-medium text-foreground">{grant.client_name ?? "Unknown app"}</span>
                <ul aria-label="What it may do" className="list-disc pl-4 text-caption text-foreground">
                  {grant.scopes.map((scope) => (
                    <li key={scope}>{scopeText(scope)}</li>
                  ))}
                </ul>
                <dl className="grid min-w-0 grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-0.5 text-caption">
                  <dt className="text-muted-foreground">Connected</dt>
                  <dd className="min-w-0 text-foreground">{when(grant.created_at)}</dd>
                  <dt className="text-muted-foreground">Last used</dt>
                  <dd className="min-w-0 text-foreground">{when(grant.last_used_at)}</dd>
                  <dt className="text-muted-foreground">Expires</dt>
                  <dd className="min-w-0 text-foreground">{when(grant.expires_at)}</dd>
                </dl>
              </div>
              <Button
                variant="secondary"
                size="sm"
                aria-label={`Disconnect ${grant.client_name ?? "app"}`}
                data-testid="connected-app-disconnect"
                onClick={() => {
                  setError(null);
                  endedRef.current = false;
                  setEnding(grant);
                }}
              >
                Disconnect
              </Button>
            </li>
          ))}
        </ul>
      )}
      <p role="status" data-testid="connected-apps-status" className="min-h-5 text-label text-muted-foreground">{status}</p>
      {ending ? (
        <ConfirmDialog
          title={`Disconnect ${ending.client_name ?? "this app"}?`}
          description="It is signed out of this workspace: its next request is refused. Runs it already started keep going. You can connect it again later."
          confirmLabel="Disconnect"
          destructive
          busy={busy}
          error={error}
          onConfirm={() => void disconnect(ending)}
          onCancel={() => setEnding(null)}
          fallbackFocus={() => headingRef.current}
          skipOpenerReturn={() => endedRef.current}
        />
      ) : null}
    </section>
  );
}
