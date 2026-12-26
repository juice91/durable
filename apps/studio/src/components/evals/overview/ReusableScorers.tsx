"use client";

import { PermissionNotice } from "@/components/access/PermissionNotice";
import { useCan } from "@/lib/permissions";
import React, { useCallback, useEffect, useState } from "react";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { toast } from "@/components/ui/Toaster";
import { DataList } from "@/components/shared/DataList";
import {
  createScorer,
  DEFAULT_JUDGE_MAX_TOKENS,
  deleteScorer,
  describeEvaluator,
  evaluatorFromForm,
  listReusableScorers,
  SCORER_KIND_LABELS,
  SCORER_KINDS,
  type JudgeForm,
  type ReusableScorer,
  type ScorerKind,
} from "@/lib/scorers";
import { Select } from "@/components/ui/Select";
import { useJudgeModels } from "@/components/evals/EvaluatorsEditor";
import { JudgeBudgetNotice } from "@/components/shared/JudgeBudgetNotice";
import { ModelPicker } from "@/components/shared/ModelPicker";

const field =
  "rounded-md border border-input bg-surface px-2 py-1.5 text-label text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

const PRIMARY: Record<ScorerKind, { label: string; placeholder: string } | null> = {
  contains: { label: "Text", placeholder: "refund" },
  regex: { label: "Pattern", placeholder: "^[A-Z]" },
  schema_valid: null,
  field_equals: { label: "Field path", placeholder: "status" },
  max_cost: { label: "Max cost (USD)", placeholder: "0.05" },
  llm_judge: null,
};

const WRITE_ACTION = ["write"] as const;

const BLANK_JUDGE: JudgeForm = { model: "", maxTokens: String(DEFAULT_JUDGE_MAX_TOKENS), includeInput: true, passThreshold: "" };

/** The LLM judge's part of the new scorer form: rubric, model, token limit and the daily cap. */
function JudgeFields({ rubric, onRubric, judge, onChange }: { rubric: string; onRubric: (value: string) => void; judge: JudgeForm; onChange: (patch: Partial<JudgeForm>) => void }) {
  const models = useJudgeModels();
  const separator = judge.model.indexOf(":");
  return (
    <div className="flex w-full min-w-0 flex-col gap-3">
      <label className="flex flex-col gap-1 text-caption text-muted-foreground">
        Rubric
        <textarea className={field} rows={3} value={rubric} placeholder="The answer is polite and names the order number." onChange={(e) => onRubric(e.target.value)} />
      </label>
      <ModelPicker
        providerId="scorer-judge-provider"
        modelId="scorer-judge-model"
        providerLabel="Judge provider"
        modelLabel="Judge model"
        provider={separator < 0 ? judge.model : judge.model.slice(0, separator)}
        name={separator < 0 ? "" : judge.model.slice(separator + 1)}
        models={models.options}
        loadError={models.error}
        onChange={({ provider, name }) => onChange({ model: provider || name ? `${provider}:${name}` : "" })}
      />
      <div className="flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1 text-caption text-muted-foreground">
          Max answer tokens
          <input className={field} inputMode="numeric" value={judge.maxTokens} onChange={(e) => onChange({ maxTokens: e.target.value })} />
        </label>
        <label className="flex flex-col gap-1 text-caption text-muted-foreground">
          Pass threshold (optional, 0 to 1)
          <input className={field} inputMode="decimal" value={judge.passThreshold} onChange={(e) => onChange({ passThreshold: e.target.value })} />
        </label>
        <label className="flex items-center gap-2 text-caption text-muted-foreground">
          <input type="checkbox" checked={judge.includeInput} onChange={(e) => onChange({ includeInput: e.target.checked })} />
          Show the judge the input
        </label>
      </div>
      <p className="text-caption text-muted-foreground">A judge is a model call on every sampled run, after the run has answered.</p>
      <JudgeBudgetNotice />
    </div>
  );
}

/**
 * Reusable scorers: named checks the worker applies to the finished runs of the agents they are
 * attached to (attach them in an agent's Editor tab). Scores appear in the trace's Scores tab.
 */
export function ReusableScorers() {
  // The library belongs to the tenant: creating and deleting a scorer is a tenant `write`.
  const mayWrite = useCan("tenant", null, "write");
  const [items, setItems] = useState<ReusableScorer[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [kind, setKind] = useState<ScorerKind>("contains");
  const [primary, setPrimary] = useState("");
  const [secondary, setSecondary] = useState("");
  const [negate, setNegate] = useState(false);
  const [regexField, setRegexField] = useState("");
  const [judge, setJudge] = useState<JudgeForm>(BLANK_JUDGE);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      setItems(await listReusableScorers(signal));
      setLoadError(null);
    } catch (err) {
      if (signal?.aborted) return;
      setItems([]);
      setLoadError(err instanceof Error && err.message ? err.message : "Could not load scorers");
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!mayWrite) return;
    if (!name.trim()) return setFormError("Enter a name.");
    const evaluator = evaluatorFromForm(kind, primary, secondary, { negate, field: regexField }, judge);
    if (typeof evaluator === "string") return setFormError(evaluator);
    setSaving(true);
    setFormError(null);
    try {
      await createScorer({ name: name.trim(), evaluator });
      setName("");
      setPrimary("");
      setSecondary("");
      setNegate(false);
      setRegexField("");
      setJudge(BLANK_JUDGE);
      await load();
    } catch (err) {
      setFormError(err instanceof Error && err.message ? err.message : "Could not save the scorer");
    } finally {
      setSaving(false);
    }
  };

  const remove = async (scorer: ReusableScorer) => {
    try {
      await deleteScorer(scorer.id);
      await load();
    } catch (err) {
      toast(err instanceof Error && err.message ? err.message : "Could not delete the scorer");
    }
  };

  const primaryField = PRIMARY[kind];
  return (
    <section aria-labelledby="reusable-scorers-title" data-testid="reusable-scorers" className="flex min-w-0 flex-col gap-3 rounded-md border border-border p-4">
      <div>
        <h2 id="reusable-scorers-title" className="text-label font-semibold text-foreground">Reusable scorers</h2>
        <p className="text-caption text-muted-foreground">
          Checks applied to an agent&apos;s finished runs once you attach them in its Editor tab. Each result is recorded on the run and shown in its trace&apos;s Scores tab.
        </p>
      </div>

      <DataList<ReusableScorer>
        label="Reusable scorers"
        testId="reusable-scorers-list"
        rows={items ?? []}
        columns={[
          { id: "name", header: "Scorer", cell: (s) => <span className="break-all font-mono">{s.name}</span>, sortable: true, sortValue: (s) => s.name },
          { id: "kind", header: "Check", cell: (s) => <Badge variant="outline">{SCORER_KIND_LABELS[s.evaluator.kind]}</Badge>, sortable: true, sortValue: (s) => SCORER_KIND_LABELS[s.evaluator.kind] },
          { id: "definition", header: "Definition", cell: (s) => <span className="break-words text-muted-foreground">{describeEvaluator(s.evaluator)}</span> },
          { id: "agents", header: "Agents", cell: (s) => `${s.agent_ids.length} ${s.agent_ids.length === 1 ? "agent" : "agents"}`, sortable: true, sortValue: (s) => s.agent_ids.length },
          ...(mayWrite
            ? [{ id: "actions", header: <span className="sr-only">Actions</span>, align: "end" as const, cell: (s: ReusableScorer) => <Button size="sm" variant="secondary" aria-label={`Delete scorer ${s.name}`} onClick={() => void remove(s)}>Delete</Button> }]
            : []),
        ]}
        getRowId={(s) => s.id}
        getRowTestId={() => "reusable-scorer"}
        searchPlaceholder={items && items.length > 0 ? "Search by name or check" : undefined}
        filterRow={(s, query) => [s.name, SCORER_KIND_LABELS[s.evaluator.kind], describeEvaluator(s.evaluator)].some((field) => field.toLowerCase().includes(query.toLowerCase()))}
        searchShortcut={false}
        noMatchText="No scorer matches the search."
        loading={items === null}
        error={loadError}
        errorTestId="reusable-scorers-error"
        onRetry={() => void load()}
        empty={{ testId: "reusable-scorers-empty", title: "No reusable scorers yet." }}
      />

      {mayWrite ? (
        <form onSubmit={submit} className="flex flex-wrap items-end gap-3" aria-label="New scorer">
          <label className="flex flex-col gap-1 text-caption text-muted-foreground">
            Name
            <input className={field} value={name} onChange={(e) => setName(e.target.value)} maxLength={100} />
          </label>
          <label className="flex flex-col gap-1 text-caption text-muted-foreground">
            Check
            <Select className={field} value={kind} onValueChange={(v) => setKind(v as ScorerKind)}>
              {SCORER_KINDS.map((k) => <option key={k} value={k}>{SCORER_KIND_LABELS[k]}</option>)}
            </Select>
          </label>
          {primaryField ? (
            <label className="flex flex-col gap-1 text-caption text-muted-foreground">
              {primaryField.label}
              <input className={field} value={primary} placeholder={primaryField.placeholder} onChange={(e) => setPrimary(e.target.value)} />
            </label>
          ) : null}
          {kind === "regex" ? (
            <>
              <label className="flex items-center gap-2 text-caption text-muted-foreground">
                <input type="checkbox" checked={negate} onChange={(e) => setNegate(e.target.checked)} />
                Must not match
              </label>
              <label className="flex flex-col gap-1 text-caption text-muted-foreground">
                Field path (optional)
                <input className={field} value={regexField} placeholder="post" onChange={(e) => setRegexField(e.target.value)} />
              </label>
            </>
          ) : null}
          {kind === "field_equals" ? (
            <label className="flex flex-col gap-1 text-caption text-muted-foreground">
              Value (JSON)
              <input className={field} value={secondary} placeholder={'"ok"'} onChange={(e) => setSecondary(e.target.value)} />
            </label>
          ) : null}
          {kind === "llm_judge" ? (
            <JudgeFields rubric={primary} onRubric={setPrimary} judge={judge} onChange={(patch) => setJudge((current) => ({ ...current, ...patch }))} />
          ) : null}
          <Button type="submit" size="sm" disabled={saving}>Add scorer</Button>
          {formError ? <p role="alert" className="w-full text-label text-destructive-text">{formError}</p> : null}
        </form>
      ) : null}
      {mayWrite ? null : <PermissionNotice kind="tenant" id={null} actions={WRITE_ACTION} />}
    </section>
  );
}
