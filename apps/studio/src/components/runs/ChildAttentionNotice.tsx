import React from "react";
import { TraceLink } from "@/components/traces/TraceLink";

/** A run below this one ended `needs_attention` (`child_attention_run_id`); nothing without one. */
export function ChildAttentionNotice({ childRunId }: { childRunId: string | null | undefined }) {
  if (!childRunId) return null;
  return (
    <div role="status" data-testid="child-attention-notice" className="rounded-md border-2 border-warning bg-warning/10 p-2 text-label text-foreground">
      <p className="font-semibold">A child run needs attention</p>
      <p className="mt-1 text-caption">
        Check it before starting the work again.{" "}
        <TraceLink runId={childRunId} tab="events" className="rounded-sm text-info-text underline underline-offset-4 outline-none focus-visible:ring-2 focus-visible:ring-ring">Open the child run</TraceLink>
      </p>
    </div>
  );
}
