"use client";

import Link from "next/link";
import React, { useCallback, useEffect, useId, useState } from "react";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { TraceLink } from "@/components/traces/TraceLink";
import { Button } from "@/components/ui/Button";
import { listBackgroundChildren, type AgentMessage, type BackgroundChild } from "@/lib/agentChildren";
import { routes } from "@/lib/routes";
import type { RunEvent } from "@/lib/runs";
import { cancelRun } from "@/lib/workflows";
import { StatusPill } from "./StatusPill";

/** How often the list is read again while a child has not ended. */
export const CHILDREN_POLL_MS = 3_000;

/** Whether the run's events show it started anything in the background (only then is the list read). */
export function hasBackgroundChildren(events: readonly RunEvent[]): boolean {
  return events.some(
    (event) =>
      (event.type === "agent_tool_started" || event.type === "workflow_tool_started") &&
      (event.data as unknown as Record<string, unknown>).mode === "background",
  );
}

const KINDS: Record<AgentMessage["kind"], string> = { send: "Message", question: "Question", reply: "Reply", notice: "Notice" };
const linkClass = "text-xs text-primary underline-offset-4 hover:underline";

const reasonText = (reason: string) => reason.replace(/^agent_message_/, "").replaceAll("_", " ");

function Message({ message }: { message: AgentMessage }) {
  return (
    <li className="min-w-0 border-l-2 border-border pl-2">
      <span className="text-xs text-muted-foreground">
        {KINDS[message.kind]} · {message.direction === "to_child" ? "To the child" : "From the child"}
        {message.state === "queued" ? " · not read yet" : null}
        {message.state === "undeliverable" ? ` · not delivered: ${reasonText(message.reason ?? "unknown")}` : null}
      </span>
      <p className="whitespace-pre-wrap break-words text-sm text-foreground">{message.body}</p>
    </li>
  );
}

function Child({ child, onStop }: { child: BackgroundChild; onStop: () => void }) {
  const name = child.name ?? (child.kind === "agent" ? "Unknown agent" : "Unknown workflow");
  const { question } = child;
  return (
    <li data-testid="background-child" className="min-w-0 space-y-2 rounded-md border border-border p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <span className="break-words font-medium text-foreground">{name}</span>
          <span className="ml-2 text-xs text-muted-foreground">{child.kind === "agent" ? "Agent" : "Workflow"}</span>
          <TraceLink runId={child.latest_run_id} data-testid="background-child-link" className={`ml-2 ${linkClass}`}>
            Open run
          </TraceLink>
        </div>
        <div className="flex items-center gap-2">
          <StatusPill status={child.status} />
          {child.active_run_id ? (
            <Button size="sm" variant="secondary" onClick={onStop} aria-label={`Stop ${name}`}>
              Stop
            </Button>
          ) : null}
        </div>
      </div>
      {child.task ? <p className="line-clamp-3 break-words text-xs text-muted-foreground">Task: {child.task}</p> : null}
      {question ? (
        <div data-testid="background-child-question" className="rounded-md border border-warning bg-card p-2">
          <p className="text-xs font-semibold text-warning-text">
            Waiting for {question.route === "person" ? "a person" : "the parent"} to answer
          </p>
          <p className="whitespace-pre-wrap break-words text-sm text-foreground">{question.body}</p>
          {question.route === "person" && question.approval_key ? (
            <Link href={routes.approval(question.run_id, question.approval_key)} className={linkClass}>
              Answer in Approvals
            </Link>
          ) : null}
        </div>
      ) : null}
      {child.messages.length > 0 ? (
        <details>
          <summary className="cursor-pointer text-xs text-muted-foreground">Messages ({child.messages.length})</summary>
          <ul className="mt-2 space-y-2">
            {child.messages.map((message) => (
              <Message key={message.id} message={message} />
            ))}
          </ul>
        </details>
      ) : null}
    </li>
  );
}

/**
 * The children a run started in the background: their status, messages and the question each waits on, with Stop for
 * one that has not ended (the ordinary run cancel).
 */
export function BackgroundChildren({ runId }: { runId: string }) {
  const [children, setChildren] = useState<BackgroundChild[] | null>(null);
  const [failed, setFailed] = useState(false);
  // Bumped to read again: by the poll, Retry and a stop.
  const [attempt, setAttempt] = useState(0);
  const reload = useCallback(() => setAttempt((n) => n + 1), []);
  const [stopping, setStopping] = useState<BackgroundChild | null>(null);
  const [busy, setBusy] = useState(false);
  const [stopError, setStopError] = useState<string | null>(null);
  const headingId = useId();

  useEffect(() => {
    setChildren(null);
    setStopping(null);
  }, [runId]);

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    listBackgroundChildren(runId, { signal: controller.signal }).then(
      (items) => {
        if (controller.signal.aborted) return;
        setChildren(items);
        setFailed(false);
        if (items.some((item) => item.active_run_id)) timer = setTimeout(reload, CHILDREN_POLL_MS);
      },
      () => {
        if (!controller.signal.aborted) setFailed(true);
      },
    );
    return () => {
      controller.abort();
      if (timer) clearTimeout(timer);
    };
  }, [runId, attempt, reload]);

  const stop = async () => {
    const target = stopping?.active_run_id;
    if (!target) return;
    setBusy(true);
    setStopError(null);
    try {
      await cancelRun(target);
      setStopping(null);
      reload();
    } catch (reason) {
      setStopError(reason instanceof Error && reason.message ? reason.message : "The run could not be stopped; try again.");
    } finally {
      setBusy(false);
    }
  };

  if (!failed && (children === null || children.length === 0)) return null;
  return (
    <section aria-labelledby={headingId} className="rounded-lg border border-border bg-card p-4">
      <h3 id={headingId} className="mb-3 text-sm font-semibold text-card-foreground">Background runs</h3>
      {failed ? (
        <div role="alert" className="mb-3 flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/40 bg-destructive/10 p-3 text-sm text-destructive-text">
          <span>Could not load the background runs</span>
          <Button size="sm" variant="secondary" onClick={reload}>Retry</Button>
        </div>
      ) : null}
      <ul className="space-y-3">
        {(children ?? []).map((child) => (
          <Child
            key={child.child_run_id}
            child={child}
            onStop={() => {
              setStopError(null);
              setStopping(child);
            }}
          />
        ))}
      </ul>
      {stopping ? (
        <ConfirmDialog
          title={`Stop ${stopping.name ?? "this run"}?`}
          description="The run and anything it started are cancelled. It reports to its parent as cancelled and takes no further messages."
          confirmLabel="Stop run"
          destructive
          busy={busy}
          error={stopError}
          onConfirm={() => void stop()}
          onCancel={() => setStopping(null)}
        />
      ) : null}
    </section>
  );
}
