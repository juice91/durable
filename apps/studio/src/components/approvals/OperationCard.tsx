"use client";

import React from "react";
import Link from "next/link";
import type { OperationCardChange, OperationCardData } from "@/lib/approvals";
import { GrantsNotice } from "./PublishGrantsLine";

// One renderer for every operation card (design: "Studio operations as cards", 4.3). The platform wrote the card from facts
// it read; everything here is drawn as text (React escapes it), never as HTML, and a link goes only to a Studio route.

function formatDateTime(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
}

/** Approve is not offered when the card's grant line says the viewer may not approve what it grants. */
export function cardBlocksApproval(card: OperationCardData): boolean {
  return card.grants?.can_approve === false;
}

/** The Studio route a card's link names: a path of this app, or an absolute URL of this origin; anything else is not linked. */
export function studioRoute(url: string | null | undefined, origin: string | null = typeof window === "undefined" ? null : window.location.origin): string | null {
  if (!url) return null;
  if (url.startsWith("/") && !url.startsWith("//")) return url;
  try {
    const parsed = new URL(url);
    return origin !== null && parsed.origin === origin ? `${parsed.pathname}${parsed.search}${parsed.hash}` : null;
  } catch {
    return null;
  }
}

function valueText(value: unknown): string {
  if (value === null || value === undefined) return "(none)";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value) ?? String(value);
  } catch {
    return String(value);
  }
}

function Change({ change }: { change: OperationCardChange }) {
  return (
    <li className="min-w-0 break-words text-sm text-foreground">
      <span className="font-mono text-caption">{change.path}</span>{" "}
      <span className="text-muted-foreground">({change.kind})</span>
      {change.kind !== "added" ? (
        <>
          {" "}
          <span className="whitespace-pre-wrap rounded-sm bg-fill-hover px-1 line-through decoration-muted-foreground">{valueText(change.before)}</span>
        </>
      ) : null}
      {change.kind !== "removed" ? (
        <>
          {" "}
          <span aria-hidden="true">→</span>{" "}
          <span className="whitespace-pre-wrap rounded-sm bg-fill-hover px-1">{valueText(change.after)}</span>
        </>
      ) : null}
    </li>
  );
}

function Lines({ label, lines, testId, tone }: { label: string; lines: string[]; testId: string; tone?: "warning" }) {
  if (lines.length === 0) return null;
  const box = tone === "warning" ? "rounded-md border border-warning/40 bg-warning/10 p-2 text-warning-text" : "text-foreground";
  return (
    <div data-testid={testId} className={box}>
      <p className="text-caption font-medium text-muted-foreground">{label}</p>
      <ul className="list-disc space-y-0.5 pl-5 text-sm">
        {lines.map((line, index) => (
          <li key={`${index}-${line}`} className="break-words">
            {line}
          </li>
        ))}
      </ul>
    </div>
  );
}

export interface OperationCardProps {
  card: OperationCardData;
  /** The approval's tool call id, for stable test ids and the grant line. */
  toolCallId: string;
}

/**
 * The card of an operation a Bot proposed: what changes, what it affects, what it widens, how to undo it, who asked and why.
 * Platform-written, so it has its own border and label, apart from anything a model draws; it holds no decision control
 * (the approval card around it decides, sending the card's hash).
 */
export function OperationCard({ card, toolCallId }: OperationCardProps) {
  const route = studioRoute(card.target.studio_url);
  return (
    <section
      data-testid={`operation-card-${toolCallId}`}
      aria-label={`Platform card: ${card.title}`}
      className="min-w-0 space-y-3 rounded-md border-2 border-primary/50 bg-surface p-3"
    >
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <p className="text-caption font-semibold uppercase tracking-wide text-primary">Platform card</p>
        {card.tier >= 3 ? (
          <p data-testid={`operation-tier-${toolCallId}`} className="text-caption font-medium text-warning-text">
            Only the signed-in person this Bot acts for can approve this
            {card.expires_at ? <>; it expires <time dateTime={card.expires_at}>{formatDateTime(card.expires_at)}</time></> : null}
          </p>
        ) : (
          <p data-testid={`operation-tier-${toolCallId}`} className="text-caption text-muted-foreground">
            Tier {card.tier}
            {card.expires_at ? <> · expires <time dateTime={card.expires_at}>{formatDateTime(card.expires_at)}</time></> : null}
          </p>
        )}
      </div>
      <h4 data-testid={`operation-title-${toolCallId}`} className="min-w-0 break-words text-base font-semibold text-foreground">
        {card.title}
      </h4>
      <p data-testid={`operation-target-${toolCallId}`} className="min-w-0 break-words text-sm text-foreground">
        <span className="text-muted-foreground">{card.target.kind}:</span> {card.target.name}
        {route ? (
          <>
            {" "}
            <Link href={route} className="text-primary underline underline-offset-4">
              Open in Studio
            </Link>
          </>
        ) : null}
      </p>
      {card.changes.length > 0 ? (
        <div data-testid={`operation-changes-${toolCallId}`}>
          <p className="text-caption font-medium text-muted-foreground">Changes</p>
          <ul className="space-y-1">
            {card.changes.map((change, index) => (
              <Change key={`${index}-${change.path}`} change={change} />
            ))}
          </ul>
          {card.changes_truncated ? (
            <p data-testid={`operation-truncated-${toolCallId}`} className="mt-1 text-caption text-muted-foreground">
              More changes than are shown here.
              {route ? (
                <>
                  {" "}
                  <Link href={route} className="text-primary underline underline-offset-4">
                    See the whole in Studio
                  </Link>
                </>
              ) : null}
            </p>
          ) : null}
        </div>
      ) : null}
      <Lines label="What happens" lines={card.effects} testId={`operation-effects-${toolCallId}`} />
      {card.grants?.message ? <GrantsNotice grants={card.grants} toolCallId={toolCallId} /> : null}
      <Lines label="Widens what the agent can do" lines={card.widens} testId={`operation-widens-${toolCallId}`} tone="warning" />
      <Lines label="Warnings" lines={card.warnings} testId={`operation-warnings-${toolCallId}`} tone="warning" />
      {card.undo ? (
        <p data-testid={`operation-undo-${toolCallId}`} className="break-words text-sm text-foreground">
          <span className="text-muted-foreground">Undo:</span> {card.undo}
        </p>
      ) : null}
      {card.needs.length > 0 ? (
        <p data-testid={`operation-needs-${toolCallId}`} className="break-words text-sm text-foreground">
          <span className="text-muted-foreground">Needs:</span> {card.needs.join(", ")}
        </p>
      ) : null}
      <p data-testid={`operation-requested-${toolCallId}`} className="break-words text-caption text-muted-foreground">
        Requested by {card.requested_by.agent_name}, acting for {card.requested_by.subject}
      </p>
      <div data-testid={`operation-why-${toolCallId}`} className="rounded-md border border-border bg-card p-2">
        <p className="text-caption font-medium text-muted-foreground">The Bot says</p>
        <p className="whitespace-pre-wrap break-words text-sm text-foreground">{card.why}</p>
      </div>
    </section>
  );
}
