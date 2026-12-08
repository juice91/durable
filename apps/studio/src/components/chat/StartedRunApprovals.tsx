"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { InboxApprovalCard } from "@/components/approvals/InboxApprovalCard";
import { WaitingCard } from "@/components/chat/waitingCards";
import { approvalId, listRunApprovals, TERMINAL_RUN_STATUSES, type Approval } from "@/lib/approvals";
import { getRun } from "@/lib/runs";
import type { StartedRun } from "./toolCalls";

/** How often a started run that has not ended is asked what it waits for. */
export const STARTED_RUN_POLL_MS = 3000;
/** The runs of a long conversation that are watched: the latest ones. */
const MAX_WATCHED_RUNS = 5;

/**
 * One started run's approvals: asked until the run ends. A card decided here stays, showing its decision,
 * after the list no longer holds it.
 */
function RunApprovals({ run }: { run: StartedRun }) {
  const [items, setItems] = useState<Approval[]>([]);
  const decided = useRef(new Set<string>());
  const [attempt, setAttempt] = useState(0);
  // Re-renders at once when a card is decided here, so that it stops counting as waiting.
  const [, setDecidedCount] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const ask = async () => {
      let ended = false;
      try {
        // The status first: a run that has ended before the list is read cannot raise another card.
        ended = TERMINAL_RUN_STATUSES.has((await getRun(run.runId)).status);
        const open = await listRunApprovals(run.runId, { signal: controller.signal });
        if (controller.signal.aborted) return;
        setItems((shown) => {
          const listed = new Set(open.map(approvalId));
          const kept = shown.filter((item) => decided.current.has(approvalId(item)) && !listed.has(approvalId(item)));
          return [...kept, ...open];
        });
      } catch {
        // Not readable now (offline, a restart): asked again.
      }
      if (!ended && !controller.signal.aborted) timer = setTimeout(() => void ask(), STARTED_RUN_POLL_MS);
    };
    void ask();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [run.runId, attempt]);

  const refresh = useCallback(() => setAttempt((value) => value + 1), []);
  if (items.length === 0) return null;
  return (
    <section aria-label="Waiting in the started run" data-testid="chat-started-run-approvals" className="mt-3 min-w-0 space-y-3">
      <p className="text-caption text-muted-foreground">The run you started waits for you. It is also listed in Approvals.</p>
      {items.map((item) => {
        return (
          <WaitingCard key={approvalId(item)} waiting={!decided.current.has(approvalId(item))}>
            <InboxApprovalCard
              approval={item}
              onConflict={refresh}
              onDecided={() => {
                decided.current.add(approvalId(item));
                setDecidedCount(decided.current.size);
                refresh();
              }}
            />
          </WaitingCard>
        );
      })}
    </section>
  );
}

/** The approval and input cards of the workflow runs this conversation started, under the transcript. */
export function StartedRunApprovals({ runs }: { runs: readonly StartedRun[] }) {
  return (
    <>
      {runs.slice(-MAX_WATCHED_RUNS).map((run) => (
        <RunApprovals key={run.runId} run={run} />
      ))}
    </>
  );
}
