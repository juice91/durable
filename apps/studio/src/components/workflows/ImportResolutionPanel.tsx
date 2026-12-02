"use client";

/**
 * An imported workflow's open items and the Architect: ask it to resolve them, watch the run, read the outcome of each
 * item beside the diff from the imported draft, and copy a tool proposal as an issue. The Architect only saves a draft;
 * publishing stays a person's step. Renders nothing for a workflow that was not imported. Tokens only.
 */
import Link from "next/link";
import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { sideBySideRows } from "@/components/agents/VersionCompare";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { CopyButton } from "@/components/ui/CopyButton";
import { useCan } from "@/lib/permissions";
import { routes } from "@/lib/routes";
import { canonicalJson, lineDiff } from "@/lib/workflowDraft";
import {
  ASK_LABEL, askArchitect, AUTH_TEXT, codeText, getImportResolution, proposalMarkdown, RESOLUTION_OUTCOME_TEXT,
  SIDE_EFFECT_TEXT, type ImportResolutionState, type ResolutionItem,
} from "@/lib/workflowImports";

export const POLL_MS = 3000;
const link = "font-medium text-foreground underline underline-offset-4";
const alertClass = "rounded-md border border-destructive/30 bg-destructive/10 p-2 text-label text-destructive-text";

function Item({ item }: { item: ResolutionItem }) {
  const { proposal } = item;
  return (
    <li className="space-y-1 border-t border-border py-2 first:border-t-0">
      <div className="flex flex-wrap items-center gap-2">
        <Badge>{RESOLUTION_OUTCOME_TEXT[item.outcome]}</Badge>
        <span className="min-w-0 break-all font-mono">{item.step_ids.join(", ") || item.id}</span>
        <span className="min-w-0 break-words text-muted-foreground">
          {item.kind === "todo" ? `${codeText(item.reason ?? "")} (${item.source_node_type ?? "unknown"})` : item.reference ?? `${codeText(item.reason ?? "")}: ${item.service ?? ""}`}
        </span>
      </div>
      {item.summary ? <p className="break-words">{item.summary}</p> : null}
      {item.change ? <p className="break-words">Changed: {item.change}</p> : null}
      {item.route ? <p className="break-words">Next: {item.route}</p> : null}
      {item.gap ? <p className="break-words">Platform gap: {item.gap}</p> : null}
      {item.note ? <p className="break-words text-warning-text">{item.note}</p> : null}
      {proposal ? (
        <div className="space-y-1 rounded-md border border-border bg-card p-2">
          <div className="flex flex-wrap items-center gap-2">
            <h4 className="font-semibold">Tool proposal: {proposal.name}</h4>
            <span className="ml-auto flex items-center gap-1">
              <span aria-hidden="true">Copy as issue</span>
              <CopyButton label={`proposal ${proposal.name} as issue`} text={() => proposalMarkdown(item, proposal)} />
            </span>
          </div>
          <p className="break-words">{proposal.purpose}</p>
          <p className="text-muted-foreground">
            Authentication: {AUTH_TEXT[proposal.auth]}. Side effects: {SIDE_EFFECT_TEXT[proposal.side_effects]}. Nothing is built or enabled.
          </p>
        </div>
      ) : null}
    </li>
  );
}

function Diff({ original, draft }: { original: unknown; draft: unknown }) {
  const rows = useMemo(
    () => sideBySideRows(lineDiff(canonicalJson(original, 2), canonicalJson(draft, 2))),
    [original, draft],
  );
  return (
    <div className="max-h-96 min-w-0 overflow-auto rounded-md border border-border" tabIndex={0} role="region" aria-label="Diff from the imported draft">
      <table className="w-full table-fixed font-mono text-xs">
        <caption className="sr-only">The imported draft on the left, the current draft on the right</caption>
        <thead className="bg-muted">
          <tr>
            <th scope="col" className="px-2 py-1 text-left font-sans font-medium text-muted-foreground">Imported</th>
            <th scope="col" className="px-2 py-1 text-left font-sans font-medium text-muted-foreground">Draft</th>
          </tr>
        </thead>
        <tbody className="bg-card text-foreground">
          {rows.map((row, i) => (
            <tr key={i}>
              {(["base", "target"] as const).map((side) => {
                const line = row[side];
                const tone = !line || line.op === "equal" ? "" : line.op === "removed" ? "bg-destructive/10" : "bg-primary/10";
                return (
                  <td key={side} className={`px-2 py-0.5 align-top ${tone}`} data-op={line?.op ?? "none"}>
                    {line && line.op !== "equal" ? <span className="sr-only">{line.op}: </span> : null}
                    <span className="whitespace-pre-wrap break-words">{line?.text ?? ""}</span>
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function ImportResolutionPanel({ workflowId, revision, onChanged }: {
  workflowId: string;
  /** The draft's revision: the open items are read again when it moves. */
  revision?: number;
  /** The Architect's run ended: the workflow page reloads the draft. */
  onChanged?: () => void;
}) {
  const id = useId();
  const mayEdit = useCan("workflow", workflowId, "edit");
  const [state, setState] = useState<ImportResolutionState | null>(null);
  const [complete, setComplete] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showDiff, setShowDiff] = useState(true);
  const running = useRef(false);
  const changed = useRef(onChanged);
  changed.current = onChanged;

  const take = useCallback((next: ImportResolutionState) => {
    if (!Array.isArray(next?.open_items)) return; // not an answer about an import
    const now = next.resolution?.status === "running";
    if (running.current && !now) changed.current?.();
    running.current = now;
    setState(next);
  }, []);

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const next = await getImportResolution(workflowId, signal);
      if (!signal?.aborted) take(next);
    } catch {
      // Not an imported workflow (404), or unreadable: the page works without the panel.
    }
  }, [workflowId, take]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load, revision]);

  const resolution = state?.resolution ?? null;
  const isRunning = resolution?.status === "running";
  useEffect(() => {
    if (!isRunning) return;
    const controller = new AbortController();
    const timer = setInterval(() => void load(controller.signal), POLL_MS);
    return () => {
      clearInterval(timer);
      controller.abort();
    };
  }, [isRunning, load]);

  if (!state || (state.open_items.length === 0 && !resolution)) return null;

  const ask = async () => {
    setBusy(true);
    setError(null);
    try {
      take(await askArchitect(workflowId, complete));
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "Could not ask the Architect.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <section aria-label="Architect on open items" className="mx-4 mt-2 max-h-[60vh] min-w-0 space-y-2 overflow-auto rounded-md border border-border bg-surface p-2 text-label text-foreground">
      <h2 className="font-semibold">Resolve with the Architect</h2>
      {state.open_items.length > 0 && !isRunning && mayEdit ? (
        <div className="flex flex-wrap items-center gap-3">
          <Button size="sm" variant="primary" disabled={busy} onClick={() => void ask()}>
            {busy ? "Asking…" : ASK_LABEL}
          </Button>
          <label htmlFor={`${id}-complete`} className="flex items-center gap-2">
            <input id={`${id}-complete`} type="checkbox" checked={complete} onChange={(event) => setComplete(event.target.checked)} />
            <span>Let it install catalog MCP servers to complete the import (each install asks you)</span>
          </label>
        </div>
      ) : null}
      {error ? <p role="alert" className={alertClass}>{error}</p> : null}
      {resolution && isRunning ? (
        <p role="status">
          {resolution.run_status === "waiting_approval" ? "The Architect waits for your approval. " : "The Architect is working. It saves a draft and publishes nothing. "}
          <Link href={routes.run(resolution.run_id)} className={link}>Open its run</Link>
          {resolution.run_status === "waiting_approval" ? <> or <Link href={routes.approvals()} className={link}>Approvals</Link></> : null}
        </p>
      ) : null}
      {resolution && !isRunning ? (
        <>
          <p role="status">
            {resolution.status === "failed" ? "The Architect's run did not finish." : resolution.changed ? "The Architect saved a new draft. Nothing was published." : "The Architect changed nothing."}{" "}
            <Link href={routes.run(resolution.run_id)} className={link}>Open its run</Link>
          </p>
          {resolution.error ? <p className="break-words text-warning-text">{resolution.error}</p> : null}
          {resolution.widens.length > 0 ? (
            <div className="text-warning-text">
              <p>Check before you publish. The new draft:</p>
              <ul className="list-inside list-disc">{resolution.widens.map((line) => <li key={line} className="break-words">{line}</li>)}</ul>
            </div>
          ) : null}
          <div className="grid min-w-0 gap-3 lg:grid-cols-2">
            <div className="min-w-0">
              <h3 className="font-semibold">Outcomes</h3>
              <ul>{resolution.items.map((item) => <Item key={item.id} item={item} />)}</ul>
            </div>
            <div className="min-w-0 space-y-1">
              <div className="flex items-center gap-2">
                <h3 className="font-semibold">Changes since the import</h3>
                <Button size="sm" variant="secondary" aria-expanded={showDiff} onClick={() => setShowDiff((v) => !v)}>
                  {showDiff ? "Hide diff" : "Show diff"}
                </Button>
              </div>
              {showDiff ? <Diff original={state.original} draft={state.draft} /> : null}
            </div>
          </div>
        </>
      ) : null}
    </section>
  );
}
