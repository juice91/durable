"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "@/lib/api";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { DataList } from "@/components/shared/DataList";
import { DateTime } from "@/components/shared/DateTime";
import { Button } from "@/components/ui/Button";
import { toast } from "@/components/ui/Toaster";
import { grantStatus, listMyGrants, revokeMyGrant, scopeText, type OAuthGrant } from "@/lib/oauthConsent";
import { routes } from "@/lib/routes";

const appName = (grant: OAuthGrant) => grant.client_name ?? "Unknown app";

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
      {load.state === "off" ? (
        <p data-testid="connected-apps-off" className="text-label text-muted-foreground">
          Connecting chat products is not enabled on this platform. An administrator has to turn it on first.
        </p>
      ) : (
        <DataList<OAuthGrant>
          label="Connected apps"
          testId="connected-apps-list"
          rows={active}
          columns={[
            { id: "app", header: "App", cell: (g) => <span className="break-words font-medium">{appName(g)}</span>, sortable: true, sortValue: appName },
            {
              id: "scopes",
              header: "What it may do",
              cell: (g) => (
                <ul aria-label="What it may do" className="min-w-48 list-disc pl-4 text-caption">
                  {g.scopes.map((scope) => (
                    <li key={scope}>{scopeText(scope)}</li>
                  ))}
                </ul>
              ),
            },
            {
              id: "connected",
              header: "Connected",
              sortable: true,
              sortValue: (g) => g.created_at,
              // The other dates sit under it: columns of their own make the table scroll at 1280 px.
              cell: (g) => (
                <span className="flex flex-col">
                  <DateTime iso={g.created_at} />
                  <span className="whitespace-nowrap text-caption text-muted-foreground">Last used <DateTime iso={g.last_used_at} /></span>
                  <span className="whitespace-nowrap text-caption text-muted-foreground">Expires <DateTime iso={g.expires_at} /></span>
                </span>
              ),
            },
            {
              id: "actions",
              header: <span className="sr-only">Actions</span>,
              align: "end",
              cell: (g) => (
                <Button
                  variant="secondary"
                  size="sm"
                  aria-label={`Disconnect ${g.client_name ?? "app"}`}
                  data-testid="connected-app-disconnect"
                  onClick={() => {
                    setError(null);
                    endedRef.current = false;
                    setEnding(g);
                  }}
                >
                  Disconnect
                </Button>
              ),
            },
          ]}
          getRowId={(g) => g.id}
          getRowTestId={() => "connected-app"}
          getRowProps={(g) => ({ "data-grant": g.id })}
          searchPlaceholder={active.length > 0 ? "Search by name or access" : undefined}
          filterRow={(g, query) => [appName(g), ...g.scopes.map(scopeText)].some((field) => field.toLowerCase().includes(query.toLowerCase()))}
          searchShortcut={false}
          noMatchText="No app matches the search."
          loading={load.state === "loading"}
          error={load.state === "error" ? load.message : null}
          errorTestId="connected-apps-error"
          onRetry={() => void refresh()}
          empty={{
            testId: "connected-apps-empty",
            title: "No app is connected.",
            description: (
              <>
                A connected app is a chat product that talks to this workspace on your behalf. To connect one, add this platform in the
                product; it shows a short code, which you approve on the{" "}
                <a href={routes.connectApprove()} className="text-foreground underline underline-offset-4 hover:no-underline">Approve a connection</a> page.
              </>
            ),
          }}
        />
      )}
      <p role="status" data-testid="connected-apps-status" className="text-label text-muted-foreground empty:-mt-3">{status}</p>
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
