"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { StatusPill } from "@/components/runs/StatusPill";
import { TERMINAL_RUN_STATUSES } from "@/lib/approvals";
import { getRun, type Run } from "@/lib/runs";
import { routes } from "@/lib/routes";

/** How often a running sub-workflow's status is read again. */
export const SUB_WORKFLOW_POLL_MS = 3000;

const LINK = "rounded-sm text-info-text underline-offset-4 outline-none hover:underline focus-visible:ring-2 focus-visible:ring-ring";

/** The child run of a `workflow` step, read until it ends (null until the first answer, or when it cannot be read). */
export function useSubWorkflowRun(runId: string): Run | null {
  const [run, setRun] = useState<Run | null>(null);
  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    setRun(null);
    const read = async () => {
      let next: Run | null = null;
      try {
        next = await getRun(runId);
      } catch {
        // Not there yet (the step is still creating it), or not readable: try again.
      }
      if (stopped) return;
      if (next) setRun(next);
      if (!next || !TERMINAL_RUN_STATUSES.has(next.status)) timer = setTimeout(read, SUB_WORKFLOW_POLL_MS);
    };
    void read();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
  }, [runId]);
  return run;
}

function runHref(run: Run | null, runId: string): string {
  return run?.workflow_id ? routes.workflowRun(run.workflow_id, runId) : routes.workflows({});
}

/** A step panel's card for the sub-workflow run: its status and the link to its run view. */
export function SubWorkflowRun({ runId }: { runId: string }) {
  const run = useSubWorkflowRun(runId);
  return (
    <div data-testid="sub-workflow-run" className="flex min-w-0 flex-wrap items-center gap-2 text-sm">
      {run ? (
        <>
          <StatusPill status={run.display_status} />
          <Link data-testid="step-child-run-link" href={runHref(run, runId)} className={LINK}>Open sub-workflow run {runId.slice(0, 8)}</Link>
          {run.workflow_version ? <span className="text-caption text-muted-foreground">version {run.workflow_version}</span> : null}
        </>
      ) : (
        <span className="text-caption text-muted-foreground">Sub-workflow run <span className="font-mono">{runId.slice(0, 8)}</span></span>
      )}
    </div>
  );
}

/** In the parent's run view: a notice, with the link, while a running `workflow` step's child waits for a person. */
export function SubWorkflowWaiting({ stepId, runId }: { stepId: string; runId: string }) {
  const run = useSubWorkflowRun(runId);
  if (run?.display_status !== "waiting_approval") return null;
  return (
    <p data-testid="sub-workflow-waiting" className="pointer-events-auto rounded-lg border border-warning bg-surface-raised p-2 text-caption text-foreground shadow-overlay">
      Step <span className="font-mono">{stepId}</span>: its sub-workflow is waiting for approval.{" "}
      <Link href={runHref(run, runId)} className={LINK}>Review it in the sub-workflow run</Link>
    </p>
  );
}
