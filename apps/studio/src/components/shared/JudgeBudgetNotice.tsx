"use client";

import React, { useEffect, useState } from "react";
import { getJudgeBudget, type JudgeBudget } from "@/lib/scorers";

/** The daily limit on LLM-judge calls and cost, with today's use. Nothing until it is known. */
export function JudgeBudgetNotice() {
  const [budget, setBudget] = useState<JudgeBudget | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    getJudgeBudget(controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setBudget(value);
      })
      .catch(() => undefined); // the notice is information only: the worker enforces the limit
    return () => controller.abort();
  }, []);

  if (!budget) return null;
  return (
    <p data-testid="judge-budget" className="w-full text-caption text-muted-foreground">
      {budget.daily_call_limit === 0
        ? "Live judging is turned off on this platform."
        : `Daily cap (UTC): ${budget.calls_today} of ${budget.daily_call_limit} judge calls used today${
            budget.daily_cost_limit_usd === null
              ? `, $${budget.cost_today_usd} spent`
              : `, $${budget.cost_today_usd} of $${budget.daily_cost_limit_usd} spent`
          }. Past the cap, judging is skipped and the run records why.`}
    </p>
  );
}
