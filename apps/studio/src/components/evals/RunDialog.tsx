"use client";

import React, { useEffect, useId, useRef, useState } from "react";
import { Button } from "@/components/ui/Button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/Dialog";
import type { Agent, AgentVersion } from "@/lib/api";
import {
  DEFAULT_MAX_CONCURRENCY,
  DEFAULT_TRIALS,
  MAX_EVAL_RESULTS,
  MAX_MAX_CONCURRENCY,
  MAX_TRIALS,
  SUGGESTED_TRIALS,
  getWarnings,
  listEvalRuns,
  meanResultCost,
  newRunId,
  startEvalRun,
  startWorkflowEvalRun,
  type EvalSuite,
  type EvalTarget,
  type EvalTargetRef,
  type SideEffectWarning,
  type StartedEvalRun,
} from "@/lib/evals";
import { knowledgeBasesOf } from "@/components/agents/knowledgeMemory";
import { formatCost } from "@/lib/format";
import { KnowledgeNote, MemoryNote, WarningIcon, alertClass, fieldClass, hintClass, labelClass, warningClass } from "./evalsUi";
import { Select } from "@/components/ui/Select";
import { useCan } from "@/lib/permissions";

/** A published version to run against: an agent's (with its spec) or a workflow's. */
export type RunVersion = Pick<AgentVersion, "version"> & Partial<Pick<AgentVersion, "spec">>;

interface RunDialogProps {
  /** What the run is against: an agent (a draft is allowed) or a workflow (published versions only). */
  target: EvalTargetRef;
  /** The agent, for an agent target: its draft, latest version and tools are checked from it. */
  agent?: Agent | null;
  versions: RunVersion[];
  suite: EvalSuite;
  hasMemory: boolean;
  onStarted: (run: StartedEvalRun) => void;
  onClose: () => void;
}

/** The target select's value: "draft" or a version number as text. */
function targetValue(target: EvalTarget): string {
  return target === null ? "" : String(target);
}

function parseTarget(value: string): EvalTarget {
  if (value === "draft") return "draft";
  const n = Number(value);
  return Number.isInteger(n) && n >= 1 ? n : null;
}

/**
 * "Run suite": against a published version (the latest by default) or the draft. The tools that run
 * for real (built-ins with side effects and MCP tools not under approval) are listed, and the run
 * button says "Run anyway" while any are. The memory note shows for an agent with memory, and the
 * knowledge note (retrieval and its embedding cost per case) when the target's spec has knowledge bases.
 */
export function RunDialog({ target: subject, agent = null, versions, suite, hasMemory, onStarted, onClose }: RunDialogProps) {
  const isWorkflow = subject.kind === "workflow";
  const id = useId();
  const published = [...versions].sort((a, b) => b.version - a.version);
  // Running the draft needs `edit` on the agent; a workflow has no draft target.
  const mayDraft = useCan("agent", isWorkflow ? undefined : subject.id, "edit") && !isWorkflow;
  const [target, setTarget] = useState<EvalTarget>(published.length > 0 ? published[0].version : isWorkflow ? null : "draft");
  const [concurrency, setConcurrency] = useState(DEFAULT_MAX_CONCURRENCY);
  const [trials, setTrials] = useState(DEFAULT_TRIALS);
  // The mean cost of one result in the suite's last run, for the estimate (null: unknown).
  const [meanCost, setMeanCost] = useState<number | null>(null);
  const [warnings, setWarnings] = useState<SideEffectWarning[] | null>(null);
  const [warningsError, setWarningsError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // One run id per dialog (and target): a retry after a network error reuses it, so the POST is idempotent.
  const runIdRef = useRef<{ key: string; id: string } | null>(null);

  useEffect(() => {
    if (isWorkflow) {
      setWarnings([]); // a workflow's steps are checked when it is published
      return;
    }
    const controller = new AbortController();
    setWarnings(null);
    setWarningsError(null);
    getWarnings(subject.id, target, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setWarnings(Array.isArray(data.warnings) ? data.warnings : []);
      })
      .catch((reason: unknown) => {
        if (controller.signal.aborted) return;
        setWarnings([]);
        setWarningsError(reason instanceof Error && reason.message ? reason.message : "The target's tools could not be checked");
      });
    return () => controller.abort();
  }, [subject.id, target, isWorkflow]);

  useEffect(() => {
    const controller = new AbortController();
    listEvalRuns(subject.id, { suiteId: suite.id, limit: 1, kind: subject.kind, signal: controller.signal })
      .then((page) => {
        if (!controller.signal.aborted) setMeanCost(meanResultCost(page.items[0]?.aggregates));
      })
      .catch(() => undefined);
    return () => controller.abort();
  }, [subject.id, subject.kind, suite.id]);

  const start = async (event: React.FormEvent) => {
    event.preventDefault();
    if (starting) return;
    setStarting(true);
    setError(null);
    const key = `${suite.id}:${targetValue(target)}:${concurrency}:${trials}`;
    if (runIdRef.current?.key !== key) runIdRef.current = { key, id: newRunId() };
    try {
      const body = { run_id: runIdRef.current.id, suite_id: suite.id, max_concurrency: concurrency, trials };
      const started = isWorkflow
        ? await startWorkflowEvalRun(subject.id, { ...body, version: target === "draft" ? null : target })
        : await startEvalRun(subject.id, { ...body, version: target });
      onStarted(started);
    } catch (reason: unknown) {
      setError(reason instanceof Error && reason.message ? reason.message : "The eval run could not be started");
      setStarting(false);
    }
  };

  // The target's spec: the draft, or the chosen published version.
  const targetSpec = isWorkflow ? null : target === "draft" ? agent?.draft_spec ?? null : published.find((v) => v.version === target)?.spec ?? null;
  const hasKnowledge = knowledgeBasesOf(targetSpec).length > 0;
  const hasWarnings = (warnings?.length ?? 0) > 0;
  const noCases = suite.case_count === 0;
  const results = suite.case_count * trials;
  const overLimit = results > MAX_EVAL_RESULTS;
  // A workflow runs only a published version, and so does someone who may not run an agent's draft.
  const noVersion = published.length === 0 ? isWorkflow || !mayDraft : false;
  const draftRefused = target === "draft" && !mayDraft;

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !starting) onClose(); }}>
      <DialogContent className="md:max-w-xl" data-testid="eval-run-dialog">
        <DialogHeader>
          <DialogTitle>Run {suite.name}</DialogTitle>
          <DialogDescription>
            Each of the {suite.case_count} {suite.case_count === 1 ? "case" : "cases"} runs as its own {isWorkflow ? "workflow" : "agent"} run, once for each run per case; the results, scores and cost are recorded.
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={(e) => void start(e)} className="min-w-0 space-y-4" aria-label="Run suite">
          {error ? <p role="alert" className={alertClass} data-testid="eval-run-error">{error}</p> : null}
          {noCases ? <p className={alertClass} data-testid="eval-run-no-cases">The suite has no cases yet.</p> : null}
          <div className="space-y-1">
            <label htmlFor={`${id}-target`} className={labelClass}>Run against</label>
            <Select id={`${id}-target`} className={fieldClass} value={targetValue(target)} onValueChange={(v) => setTarget(parseTarget(v))} disabled={starting} data-testid="eval-run-target">
              {published.map((v, i) => (
                <option key={v.version} value={String(v.version)}>
                  v{v.version}
                  {i === 0 ? " (latest)" : ""}
                </option>
              ))}
              {mayDraft ? <option value="draft">Draft</option> : null}
            </Select>
            <p className={hintClass}>
              {target === "draft"
                ? "The unpublished draft, frozen when the run starts."
                : published.length === 0
                  ? `The ${subject.kind} has no published version.`
                  : "A published version."}
            </p>
          </div>
          <div className="space-y-1">
            <label htmlFor={`${id}-concurrency`} className={labelClass}>Cases at a time</label>
            <Select id={`${id}-concurrency`} className={fieldClass} value={String(concurrency)} onValueChange={(v) => setConcurrency(Number(v))} disabled={starting} data-testid="eval-run-concurrency">
              {Array.from({ length: MAX_MAX_CONCURRENCY }, (_, i) => i + 1).map((n) => (
                <option key={n} value={String(n)}>{n}</option>
              ))}
            </Select>
          </div>
          <div className="space-y-1">
            <label htmlFor={`${id}-trials`} className={labelClass}>Runs per case</label>
            <Select id={`${id}-trials`} className={fieldClass} value={String(trials)} onValueChange={(v) => setTrials(Number(v))} disabled={starting} data-testid="eval-run-trials">
              {Array.from({ length: MAX_TRIALS }, (_, i) => i + 1).map((n) => (
                <option key={n} value={String(n)}>{n}{n === SUGGESTED_TRIALS ? " (suggested for a decision)" : ""}</option>
              ))}
            </Select>
            <p className={hintClass} data-testid="eval-run-estimate">
              {results} {results === 1 ? "run" : "runs"} ({suite.case_count} × {trials}), at most {MAX_EVAL_RESULTS.toLocaleString("en-US")}. Estimated cost:{" "}
              {meanCost === null ? "unknown (the suite has no earlier run with a cost)" : `about ${formatCost(meanCost * results) ?? "—"}`}.
            </p>
            {overLimit ? (
              <p role="alert" className={alertClass} data-testid="eval-run-over-limit">
                {results.toLocaleString("en-US")} runs is over the limit of {MAX_EVAL_RESULTS.toLocaleString("en-US")}: lower the runs per case or remove cases.
              </p>
            ) : null}
          </div>
          {hasMemory ? <MemoryNote /> : null}
          {hasKnowledge ? <KnowledgeNote /> : null}
          {warnings === null ? (
            <p className={hintClass} role="status">Checking the target&apos;s tools…</p>
          ) : hasWarnings ? (
            <div className={warningClass} role="alert" data-testid="eval-run-warnings">
              <p className="flex min-w-0 items-start gap-2 font-medium">
                <WarningIcon />
                <span className="min-w-0">These tools run for real in every case that calls them:</span>
              </p>
              <ul className="mt-2 list-disc space-y-1 pl-6">
                {warnings.map((w) => (
                  <li key={`${w.kind}:${w.tool}`} className="break-words" data-testid="eval-run-warning">
                    <span className="font-mono">{w.tool}</span> — {w.message}
                  </li>
                ))}
              </ul>
              <p className="mt-2">Gate a tool with “Require approval” in the Editor to have it denied during evaluation instead.</p>
            </div>
          ) : warningsError ? (
            <div className={warningClass} role="alert">
              <p className="flex min-w-0 items-start gap-2">
                <WarningIcon />
                <span className="min-w-0">
                  The target&apos;s tools could not be checked for side effects, so any of them may run for real:{" "}
                  <span data-testid="eval-run-warnings-error">{warningsError}</span>
                </span>
              </p>
            </div>
          ) : null}
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={onClose} disabled={starting}>Cancel</Button>
            <Button
              type="submit"
              // Side-effect tools: destructive. An unchecked target: not the primary (safe-looking) style.
              variant={hasWarnings ? "destructive" : warningsError ? "secondary" : "primary"}
              disabled={starting || noCases || noVersion || draftRefused || overLimit || warnings === null}
              data-testid="eval-run-start"
            >
              {starting ? "Starting…" : hasWarnings ? "Run anyway" : "Run"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
