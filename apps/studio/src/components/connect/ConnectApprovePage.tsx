"use client";

import React, { useEffect, useId, useState } from "react";
import { PageHeader } from "@/components/frame/PageHeader";
import { Button } from "@/components/ui/Button";
import { ApiError } from "@/lib/api";
import { approveConsent, denyConsent, lookupConsent, scopeText, type ConsentView } from "@/lib/oauthConsent";
import { isSafeHttpUrl } from "@/lib/safeUrl";

const fieldClass =
  "w-full min-w-0 rounded-md border border-input bg-surface px-3 py-1.5 font-mono text-label uppercase text-foreground outline-none placeholder:text-muted-foreground focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50";
const labelClass = "block text-label font-medium text-foreground";
const hintClass = "text-caption text-muted-foreground";
const alertClass = "rounded-md border border-destructive/30 bg-destructive/10 p-3 text-body text-destructive-text";
const warningClass = "rounded-md border border-warning/30 bg-warning/10 p-3 text-body text-foreground";

type Phase =
  | { name: "enter" }
  | { name: "review"; view: ConsentView }
  | { name: "approved" }
  | { name: "denied" }
  | { name: "returning"; decision: "Approved" | "Denied"; host: string; to: string };

/** The API's refusals in the words a person needs. The server answers 404 for a wrong or old code and when the
 * feature is off (it does not say which), 429 after too many wrong codes, 409 when the request was decided already. */
function refusal(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 404) return "That code is not valid, or it has expired. Check the code in the chat product, or start the connection there again.";
    if (error.status === 429) return "Too many attempts, try again in 15 minutes.";
    if (error.status === 409) return "This request was already decided. Start the connection in the chat product again if you still want it.";
    if (error.status === 403 || error.status === 401) return "Your account may not approve connections. Ask a workspace editor or admin.";
    if (error.status === 422) return "Tick at least one thing the chat product may do, or deny the request.";
  }
  return error instanceof Error && error.message ? error.message : "Something went wrong. Try again.";
}

/**
 * Where a person types the code a chat product shows and decides what it may do (docs/mcp-control.md, "Connect an OAuth
 * client"). The code is the only link between the chat product's page and this one, so the card says who is asking, for
 * what, and whether this browser is the one that opened the chat product's sign-in page. If it is, the decision answers
 * with the way back and this page takes it; otherwise the chat product's page, still waiting, finishes by itself.
 */
export function ConnectApprovePage() {
  const id = useId();
  const [phase, setPhase] = useState<Phase>({ name: "enter" });
  const [code, setCode] = useState("");
  const [scopes, setScopes] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Leaves after the "Returning to …" status is on screen.
  const leaveTo = phase.name === "returning" ? phase.to : null;
  useEffect(() => {
    if (leaveTo !== null) window.location.replace(leaveTo);
  }, [leaveTo]);

  const decided = (decision: "Approved" | "Denied", view: ConsentView, to: string | null) => {
    if (isSafeHttpUrl(to)) setPhase({ name: "returning", decision, host: view.redirect_host, to });
    else setPhase(decision === "Approved" ? { name: "approved" } : { name: "denied" });
  };

  const guard = async (work: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await work();
    } catch (reason) {
      setError(refusal(reason));
    } finally {
      setBusy(false);
    }
  };

  const look = (event: React.FormEvent) => {
    event.preventDefault();
    void guard(async () => {
      const view = await lookupConsent(code);
      setScopes(view.scopes);
      setPhase({ name: "review", view });
    });
  };

  return (
    <>
      <PageHeader crumbs={[{ label: "Approve a connection" }]} />
      <div className="mx-auto w-full max-w-xl space-y-4 p-4" data-testid="connect-approve-page">
        {error ? <p role="alert" className={alertClass} data-testid="connect-error">{error}</p> : null}

        {phase.name === "enter" ? (
          <form onSubmit={look} className="space-y-3" data-testid="connect-code-form">
            <p className={hintClass}>A chat product asked to connect to this workspace and showed you a code. Enter the code to see what it wants.</p>
            <div className="space-y-1">
              <label htmlFor={`${id}-code`} className={labelClass}>Enter the code</label>
              <input
                id={`${id}-code`}
                data-testid="connect-code"
                value={code}
                onChange={(event) => setCode(event.target.value)}
                maxLength={9}
                autoComplete="off"
                autoCapitalize="characters"
                spellCheck={false}
                placeholder="ABCD-EFGH"
                className={fieldClass}
                required
              />
            </div>
            <Button type="submit" disabled={busy || code.trim() === ""} data-testid="connect-look-up">Continue</Button>
          </form>
        ) : null}

        {phase.name === "review" ? (
          <section aria-labelledby={`${id}-card`} className="space-y-3" data-testid="connect-card">
            <h2 id={`${id}-card`} className="text-label font-semibold text-foreground">{phase.view.client_name} wants to connect</h2>
            <p className={hintClass}>After you approve, it returns to <code className="break-all">{phase.view.redirect_host}</code>.</p>
            {phase.view.same_browser ? null : (
              <p role="note" className={warningClass} data-testid="connect-other-browser">
                This browser did not open the chat product&apos;s sign-in page. Approve only if you started this connection yourself.
              </p>
            )}
            <fieldset className="min-w-0 space-y-1.5">
              <legend className={labelClass}>It may</legend>
              {phase.view.scopes.map((scope) => (
                <label key={scope} className="flex items-start gap-2 text-label text-foreground">
                  <input
                    type="checkbox"
                    data-testid={`connect-scope-${scope}`}
                    className="mt-1"
                    checked={scopes.includes(scope)}
                    onChange={(event) => setScopes(event.target.checked ? [...scopes, scope] : scopes.filter((s) => s !== scope))}
                  />
                  <span>{scopeText(scope)}</span>
                </label>
              ))}
            </fieldset>
            <p className={hintClass}>You can end the connection at any time from your account&apos;s connections.</p>
            <div className="flex flex-wrap gap-2">
              <Button
                variant="primary"
                disabled={busy || scopes.length === 0}
                data-testid="connect-approve"
                onClick={() => void guard(async () => {
                  const done = await approveConsent(phase.view.request_id, scopes);
                  decided("Approved", phase.view, done.redirect_to);
                })}
              >
                Approve
              </Button>
              <Button
                disabled={busy}
                data-testid="connect-deny"
                onClick={() => void guard(async () => {
                  decided("Denied", phase.view, await denyConsent(phase.view.request_id));
                })}
              >
                Deny
              </Button>
            </div>
          </section>
        ) : null}

        {phase.name === "returning" ? (
          <p role="status" className={hintClass} data-testid="connect-returning">{phase.decision}. Returning to {phase.host}…</p>
        ) : null}
        {phase.name === "approved" ? (
          <p role="status" className={hintClass} data-testid="connect-approved">Approved. Go back to the app&apos;s Durable tab, which keeps waiting and finishes the connection by itself.</p>
        ) : null}
        {phase.name === "denied" ? (
          <p role="status" className={hintClass} data-testid="connect-denied">Denied. The chat product was not connected.</p>
        ) : null}
      </div>
    </>
  );
}
