"use client";

/**
 * The Architect page's workflow form: describe a workflow and let the drafter fill it in, or build it as
 * rows (agent, parallel, tool, workflow, sleep, foreach, loop, approval and input steps, run in order; an open todo item
 * from an import is shown, never added), see the graph it compiles to, save a draft or save
 * and go live (with its agents that have no published version, if the person keeps that ticked), and once it is live put it on a schedule. Everything is the restricted format of
 * `lib/architect-workflow.ts`; the API validates and compiles the real workflow. It starts empty, or with the draft
 * of an existing workflow (`initial`), which a save then updates. Tokens only.
 */
import { PermissionNotice } from "@/components/access/PermissionNotice";
import { useCan } from "@/lib/permissions";
import React, { useCallback, useMemo, useState } from "react";
import { ArrowDown, ArrowUp, Plus, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { IconButton } from "@/components/ui/IconButton";
import Link from "next/link";
import { PublishWarnings } from "@/components/agents/PublishWarnings";
import { PublishAgentsChoice } from "@/components/workflows/PublishAgentsChoice";
import { routes } from "@/lib/routes";
import { WorkflowCanvas } from "@/components/workflows/WorkflowGraph";
import { cronPreview } from "@/components/workflows/cronPreview";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import { DrafterFailure } from "./ArchitectModel";
import { createSchedule, type WorkflowSchedule } from "@/lib/schedules";
import {
  ArchitectApiError,
  MAX_BRANCHES,
  MAX_WORKFLOW_STEPS,
  MIN_BRANCHES,
  compilePreview,
  draftWorkflow,
  emptySpec,
  newStep,
  nextStepId,
  placeholdersFor,
  problemsFor,
  referencedAgents,
  rowsFromSteps,
  saveWorkflow,
  stepsFromRows,
  type StepProblems,
  type WfAgentListItem,
  type WfBranchRow,
  type WfOptions,
  type WfRow,
  type WfSaved,
  type WfSpec,
} from "@/lib/architect-workflow";
import { Select } from "@/components/ui/Select";
import { byIntegration, INTEGRATIONS_TITLE } from "@/lib/toolIntegrations";

export interface WorkflowFormProps {
  /** GET /architect/options: the tools and the Architect-made agents a step may use. */
  options: WfOptions;
  /** GET /architect `agents`: the Architect-made agents, to name the ones a step still points at. */
  agents: readonly WfAgentListItem[];
  /** An existing workflow: its restricted spec, its latest version (null: never published), the revision of the
   *  draft that was read, its row id, and whether it is archived (then the form is read-only). */
  initial?: { spec: WfSpec; version: number | null; revision?: number | null; workflowId?: string; archived?: boolean };
  /** After every successful save. */
  onSaved?: (saved: WfSaved, spec: WfSpec) => void;
  /** After a refused save over a newer draft, "Reload the latest" asks the page to read the workflow again. */
  onReload?: () => void;
}

const field = "w-full rounded-md border border-input bg-background px-3 py-2 text-body text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";
const labelClass = "text-label font-medium text-foreground";
const alertClass = "rounded-md border border-destructive/30 bg-destructive/10 p-2 text-label text-destructive-text";
const NO_PROBLEMS: StepProblems = { byStep: {}, general: [] };

const KIND_LABELS = {
  agent: "Agent", parallel: "Parallel", tool: "Tool", mcp_tool: "MCP tool", workflow: "Workflow", sleep: "Sleep", foreach: "For each", loop: "Loop",
  approval: "Approval", input: "Input", todo: "Open item", branch: "Branch",
} as const;
/** The kinds a person may add (a todo only comes from an import; a branch only from a draft). */
const ADDABLE = ["agent", "parallel", "tool", "mcp_tool", "workflow", "sleep", "foreach", "loop", "approval", "input"] as const;

function browserTimezone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}

/** An agent picker; an agent the step points at that is not offered stays selectable and says so. */
function AgentSelect({ id, value, onChange, options, agents, label = "Agent" }: {
  id: string;
  value: string;
  onChange: (value: string) => void;
  options: WfOptions["agents"];
  agents: readonly WfAgentListItem[];
  label?: string;
}) {
  const offered = options.some((a) => a.id === value);
  const known = agents.find((a) => a.id === value);
  return (
    <div className="space-y-1">
      <label htmlFor={id} className={labelClass}>{label}</label>
      <Select id={id} value={value} onValueChange={(v) => onChange(v)} className={field}>
        <option value="">Choose an agent</option>
        {options.map((a) => <option key={a.id} value={a.id}>{a.name} ({a.id})</option>)}
        {value && !offered ? <option value={value}>{known?.name ?? value} ({value}, not available)</option> : null}
      </Select>
    </div>
  );
}

/** A prompt box with the placeholders that are valid at this step. */
function PromptField({ id, value, onChange, placeholders }: {
  id: string;
  value: string;
  onChange: (value: string) => void;
  placeholders: readonly string[];
}) {
  const ref = React.useRef<HTMLTextAreaElement>(null);
  const insert = (token: string) => {
    if (!token) return;
    const box = ref.current;
    const at = box?.selectionStart ?? value.length;
    const end = box?.selectionEnd ?? at;
    onChange(`${value.slice(0, at)}${token}${value.slice(end)}`);
  };
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between gap-2">
        <label htmlFor={id} className={labelClass}>Prompt</label>
        <Select aria-label="Insert placeholder" value="" onValueChange={(v) => insert(v)} className="rounded-md border border-input bg-background px-2 py-1 text-caption text-foreground">
          <option value="">Insert placeholder</option>
          {placeholders.map((p) => <option key={p} value={p}>{p}</option>)}
        </Select>
      </div>
      <textarea ref={ref} id={id} value={value} onChange={(e) => onChange(e.target.value)} rows={3} maxLength={4000} className={`${field} font-mono`} />
    </div>
  );
}

/** A text or JSON field of a step row. */
function TextField({ id, label, value, onChange, rows = 1, help }: {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  rows?: number;
  help?: string;
}) {
  const shared = { id, value, spellCheck: false, "aria-describedby": help ? `${id}-help` : undefined, className: `${field} font-mono` };
  return (
    <div className="space-y-1">
      <label htmlFor={id} className={labelClass}>{label}</label>
      {rows > 1
        ? <textarea {...shared} rows={rows} onChange={(e) => onChange(e.target.value)} />
        : <input {...shared} onChange={(e) => onChange(e.target.value)} />}
      {help ? <p id={`${id}-help`} className="text-caption text-muted-foreground">{help}</p> : null}
    </div>
  );
}

const BODY_HELP = 'A JSON object {"steps": [...]} in the same step format. A body step reads the loop as {"$ref": "loop.<this step id>.item"} (or .state, .index).';

function Problems({ messages }: { messages: readonly string[] | undefined }) {
  if (!messages || messages.length === 0) return null;
  return (
    <div role="alert" className={`${alertClass} space-y-1`}>
      {messages.map((m) => <p key={m}>{m}</p>)}
    </div>
  );
}

const CREATE_ACTION = ["create"] as const;
const EDIT_ACTIONS = ["edit", "publish"] as const;

/** An MCP tool step's fields: the server, one of its tools, and the arguments. A server or tool that is not in the
 *  options stays selected, marked as not available; a step may be saved without a server (it cannot go live so). */
function McpToolFields({ row, servers, placeholders, error, onChange }: {
  row: Extract<WfRow, { kind: "mcp_tool" }>;
  servers: NonNullable<WfOptions["mcp_servers"]>;
  placeholders: readonly string[];
  error: string | undefined;
  onChange: (patch: { server?: string; tool?: string; paramsText?: string }) => void;
}) {
  const known = servers.find((s) => s.id === row.server);
  const tools = known?.tools ?? [];
  return (
    <>
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="space-y-1">
          <label htmlFor={`${row.key}-server`} className={labelClass}>MCP server</label>
          <Select id={`${row.key}-server`} value={row.server} onValueChange={(server) => onChange({ server, tool: servers.find((s) => s.id === server)?.tools.includes(row.tool) ? row.tool : "" })} className={field}>
            <option value="">Choose a server</option>
            {servers.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
            {row.server && !known ? <option value={row.server}>{row.server} (not available)</option> : null}
          </Select>
        </div>
        <div className="space-y-1">
          <label htmlFor={`${row.key}-tool`} className={labelClass}>Tool</label>
          <Select id={`${row.key}-tool`} value={row.tool} onValueChange={(tool) => onChange({ tool })} className={field}>
            <option value="">Choose a tool</option>
            {tools.map((t) => <option key={t} value={t}>{t}</option>)}
            {row.tool && !tools.includes(row.tool) ? <option value={row.tool}>{row.server ? `${row.tool} (not available)` : row.tool}</option> : null}
          </Select>
        </div>
      </div>
      <div className="space-y-1">
        <label htmlFor={`${row.key}-params`} className={labelClass}>Parameters</label>
        <textarea id={`${row.key}-params`} value={row.paramsText} onChange={(e) => onChange({ paramsText: e.target.value })} rows={3} spellCheck={false} placeholder='{"title": "{{previous}}"}' className={`${field} font-mono`} />
        <p className="text-caption text-muted-foreground">The tool&apos;s arguments as a JSON object. A value that uses a placeholder is exactly that placeholder: {placeholders.join(", ")}.</p>
        <Problems messages={error ? [error] : undefined} />
      </div>
      <p className="text-caption text-muted-foreground">The step runs as published, without asking each time. Put an approval step before it when a person should decide.</p>
    </>
  );
}

/** The tool step's choices: the general tools, then each integration's under its own heading. A function, not a
 * component: `Select` reads its `<option>` and `<optgroup>` children. */
function toolOptions(tools: WfOptions["tools"]) {
  const { general, services } = byIntegration(tools, (tool) => tool.integration);
  const option = (t: WfOptions["tools"][number]) => (
    <option key={t.id} value={t.id}>{t.title} ({t.id}){t.requires_approval ? " · needs approval" : ""}</option>
  );
  return (
    <>
      {general.map(option)}
      {services.map(({ service, items }) => (
        <optgroup key={service} label={`${INTEGRATIONS_TITLE}: ${service}`}>{items.map(option)}</optgroup>
      ))}
    </>
  );
}

/** The `agents` of an `agent_not_published` refusal (`slug`, or `id`, is what a step names). */
function refusedAgents(list: unknown): { slug: string; name: string; agentId?: string }[] {
  if (!Array.isArray(list)) return [];
  return (list as { id?: string | null; slug?: string | null; name?: string; agent_id?: string }[]).flatMap((a) => {
    const slug = a.slug ?? a.id;
    return slug ? [{ slug, name: a.name ?? slug, agentId: a.agent_id }] : [];
  });
}

export function WorkflowForm({ options, agents, initial, onSaved, onReload }: WorkflowFormProps) {
  const [name, setName] = useState(initial?.spec.name ?? "");
  const [slug, setSlug] = useState(initial?.spec.id ?? "");
  const [description, setDescription] = useState(initial?.spec.description ?? "");
  const [inputDescription, setInputDescription] = useState(initial?.spec.input_description ?? emptySpec().input_description);
  // A workflow with its own input schema edits it as JSON; null: the one text input.
  const [schemaText, setSchemaText] = useState(() => (initial?.spec.input_schema ? JSON.stringify(initial.spec.input_schema, null, 2) : null));
  const [outputSchema, setOutputSchema] = useState(initial?.spec.output_schema ?? null);
  const [rows, setRows] = useState<WfRow[]>(() => rowsFromSteps(initial?.spec.steps ?? []));
  const [runDuration, setRunDuration] = useState(initial?.spec.max_run_duration ?? null);
  const [version, setVersion] = useState<number | null>(initial?.version ?? null);
  const [revision, setRevision] = useState<number | null>(initial?.revision ?? null);

  const [describe, setDescribe] = useState("");
  const [filling, setFilling] = useState(false);
  const [assumptions, setAssumptions] = useState<string[]>([]);
  const [dropped, setDropped] = useState<{ kind: string; id: string }[]>([]);
  const [fillError, setFillError] = useState<string[] | null>(null);
  const [unusable, setUnusable] = useState<{ answer: string | null; problems: string[] } | null>(null);

  const [saving, setSaving] = useState<"draft" | "publish" | null>(null);
  const [saved, setSaved] = useState<WfSaved | null>(null);
  const [problems, setProblems] = useState<StepProblems>(NO_PROBLEMS);
  const [formErrors, setFormErrors] = useState<string[]>([]);
  const [paramErrors, setParamErrors] = useState<Record<string, string>>({});
  const [conflict, setConflict] = useState<{ kind: "version" | "draft"; latest: number | null; revision: number | null } | null>(null);

  // Going live publishes the step agents that have no published version too, unless unticked.
  const [publishAgents, setPublishAgents] = useState(true);
  // Agents the API refused to go live without: the page's list may be older than the agents.
  const [refused, setRefused] = useState<{ slug: string; name: string; agentId?: string }[]>([]);

  const { steps } = useMemo(() => stepsFromRows(rows), [rows]);
  const draftAgents = useMemo(
    () =>
      referencedAgents(steps).flatMap((slug) => {
        const known = agents.find((a) => a.id === slug);
        const named = refused.find((a) => a.slug === slug);
        if (known && known.versions === 0 && !known.archived) return [{ key: slug, name: known.name, agentId: known.agent_id }];
        return named ? [{ key: slug, name: named.name, agentId: named.agentId }] : [];
      }),
    [steps, agents, refused],
  );
  const inputSchema = useMemo(() => parseSchema(schemaText), [schemaText]);
  const current: WfSpec = useMemo(
    () => ({
      name, id: slug.trim() || null, description, input_description: inputDescription, max_run_duration: runDuration,
      input_schema: inputSchema.schema, output_schema: outputSchema, steps,
    }),
    [name, slug, description, inputDescription, runDuration, inputSchema, outputSchema, steps],
  );
  const preview = useMemo(() => compilePreview(current), [current]);
  const defaultAgent = options.agents[0]?.id ?? "";

  const patchRow = useCallback((key: string, patch: Partial<WfRow>) => {
    setRows((all) => all.map((row) => (row.key === key ? ({ ...row, ...patch } as WfRow) : row)));
  }, []);
  const patchBranch = (key: string, branchKey: string, patch: Partial<{ id: string; agent: string; prompt: string; text: string }>) => {
    setRows((all) => all.map((row) => (row.key === key && row.kind === "parallel" ? { ...row, branches: row.branches.map((b) => (b.key === branchKey ? ({ ...b, ...patch } as WfBranchRow) : b)) } : row)));
  };
  const move = (index: number, by: -1 | 1) => {
    setRows((all) => {
      const to = index + by;
      if (to < 0 || to >= all.length) return all;
      const next = [...all];
      [next[index], next[to]] = [next[to], next[index]];
      return next;
    });
  };
  const addRow = (kind: (typeof ADDABLE)[number]) => {
    setRows((all) => {
      const [row] = rowsFromSteps([newStep(kind, stepsFromRows(all).steps, defaultAgent)]);
      return [...all, row];
    });
  };

  const fillIn = async () => {
    if (!describe.trim() || filling) return;
    setFilling(true);
    setFillError(null);
    setUnusable(null);
    try {
      const result = await draftWorkflow(describe.trim(), current.steps.length > 0 ? current : null);
      setName(result.spec.name ?? "");
      setSlug(result.spec.id ?? "");
      setDescription(result.spec.description ?? "");
      setInputDescription(result.spec.input_description ?? emptySpec().input_description);
      setRows(rowsFromSteps(result.spec.steps ?? []));
      // The page drafter does not write these: what the workflow already had stays. Its steps are written for the
      // one text input, so an own input schema goes unless the answer states one.
      setRunDuration((was) => result.spec.max_run_duration ?? was);
      setOutputSchema((was) => result.spec.output_schema ?? was);
      setSchemaText(result.spec.input_schema ? JSON.stringify(result.spec.input_schema, null, 2) : null);
      setAssumptions(result.assumptions ?? []);
      setDropped(result.dropped ?? []);
      setProblems(NO_PROBLEMS);
      setFormErrors([]);
      setSaved(null);
    } catch (reason: unknown) {
      if (reason instanceof ArchitectApiError && (reason.code === "draft_invalid" || reason.code === "draft_failed")) {
        const answer = reason.raw ?? (typeof reason.body.error === "string" ? reason.body.error : null);
        setUnusable({ answer, problems: reason.problems });
      } else {
        setFillError([reason instanceof Error ? reason.message : "The drafter could not answer."]);
      }
    } finally {
      setFilling(false);
    }
  };

  // Drafting and a new workflow need `create`; an existing one `edit` to save and `publish` to go live.
  const [existing] = useState(initial?.workflowId); // as opened: a new workflow stays "new" after its first save
  const readOnly = initial?.archived === true;
  const mayCreate = useCan("workflow", null, "create");
  const mayEditThis = useCan("workflow", existing, "edit");
  const mayPublishThis = useCan("workflow", existing, "publish");
  const maySave = !readOnly && (existing ? mayEditThis : mayCreate);
  const mayPublish = !readOnly && (existing ? mayPublishThis : mayCreate);
  const save = async (publish: boolean, expected: { version: number | null; revision: number | null } = { version, revision }) => {
    if (saving) return;
    const built = stepsFromRows(rows);
    const own: string[] = [];
    if (!name.trim()) own.push("Give the workflow a name.");
    if (built.steps.length === 0) own.push("Add at least one step.");
    for (const { problems: list } of [preview]) for (const p of list) own.push(p.message);
    if (inputSchema.error) own.push(inputSchema.error);
    setParamErrors(built.errors);
    if (own.length > 0 || Object.keys(built.errors).length > 0) {
      setFormErrors(own);
      return;
    }
    setSaving(publish ? "publish" : "draft");
    setFormErrors([]);
    setProblems(NO_PROBLEMS);
    setConflict(null);
    try {
      const result = await saveWorkflow({ ...current, steps: built.steps }, { publish, expectedVersion: expected.version, expectedRevision: expected.revision, publishAgents: publishAgents && draftAgents.length > 0 });
      if (result.published) setRefused([]);
      setSaved(result);
      setVersion(result.version);
      setRevision(result.revision ?? null);
      setSlug(result.id);
      onSaved?.(result, { ...current, id: result.id, steps: built.steps });
    } catch (reason: unknown) {
      if (reason instanceof ArchitectApiError && reason.code === "version_mismatch") {
        setConflict({ kind: "version", latest: reason.latestVersion, revision: null });
      } else if (reason instanceof ArchitectApiError && reason.code === "revision_mismatch") {
        setConflict({ kind: "draft", latest: reason.latestVersion, revision: reason.currentRevision });
      } else if (reason instanceof ArchitectApiError && reason.status === 422) {
        if (reason.code === "agent_not_published") setRefused(refusedAgents(reason.body.agents));
        setProblems(problemsFor(reason, { ...current, steps: built.steps }));
      } else {
        setFormErrors([reason instanceof Error ? reason.message : "Could not save the workflow."]);
      }
    } finally {
      setSaving(null);
    }
  };

  const saveOver = () => {
    if (!conflict) return;
    const over = { version: conflict.latest, revision: conflict.revision };
    setVersion(over.version);
    setRevision(over.revision);
    void save(false, over);
  };

  const stepNumber = (index: number) => index + 1;

  return (
    <div className="flex flex-col gap-6" data-testid="workflow-form">
      {readOnly ? (
        <p role="status" className="rounded-md border border-warning/40 bg-warning/10 p-3 text-label text-warning-text">
          This workflow is archived, so the form is read-only. Unarchive it on <Link href={routes.workflow(existing ?? "")} className="underline underline-offset-4">its page</Link> to change it.
        </p>
      ) : null}
      <fieldset disabled={readOnly} className="flex min-w-0 flex-col gap-6">
        <section aria-labelledby="wf-describe-title" className="space-y-2">
          <h2 id="wf-describe-title" className="text-title font-medium text-foreground">Describe</h2>
          <label htmlFor="wf-describe" className={labelClass}>Describe the workflow</label>
          <textarea id="wf-describe" value={describe} onChange={(e) => setDescribe(e.target.value)} rows={3} maxLength={8000} placeholder="What should happen, in what order, and which agents do it" className={field} />
          <div className="flex items-center gap-2">
            {mayCreate && !readOnly ? (
              <Button variant="secondary" onClick={fillIn} disabled={filling || !describe.trim()}>{filling ? "Drafting…" : "Fill in the form"}</Button>
            ) : null}
            <p className="text-caption text-muted-foreground">The drafter fills the form below; nothing is saved until you save.</p>
          </div>
          {unusable ? <DrafterFailure answer={unusable.answer} problems={unusable.problems} /> : null}
          {fillError ? (
            <div role="alert" className={`${alertClass} space-y-1`}>
              {fillError.map((m) => <p key={m}>{m}</p>)}
            </div>
          ) : null}
          {assumptions.length > 0 ? (
            <div className="rounded-md border border-border bg-surface p-3 text-label text-foreground" data-testid="workflow-assumptions">
              <p className="font-medium">Assumptions</p>
              <ul className="mt-1 list-inside list-disc space-y-0.5">{assumptions.map((a) => <li key={a}>{a}</li>)}</ul>
            </div>
          ) : null}
          {dropped.length > 0 ? (
            <p className="rounded-md border border-warning/40 bg-warning/10 p-2 text-label text-warning-text">
              Left out because they are not available here: {dropped.map((d) => `${d.kind} ${d.id}`).join(", ")}.
            </p>
          ) : null}
        </section>

        <section aria-labelledby="wf-details-title" className="grid gap-3 sm:grid-cols-2">
          <h2 id="wf-details-title" className="text-title font-medium text-foreground sm:col-span-2">Workflow</h2>
          <div className="space-y-1">
            <label htmlFor="wf-name" className={labelClass}>Name</label>
            <input id="wf-name" value={name} onChange={(e) => setName(e.target.value)} maxLength={80} className={field} />
          </div>
          <div className="space-y-1">
            <label htmlFor="wf-id" className={labelClass}>Id</label>
            <input id="wf-id" value={slug} onChange={(e) => setSlug(e.target.value)} readOnly={saved !== null || version !== null || existing !== undefined} placeholder="Made from the name" spellCheck={false} className={`${field} font-mono`} />
          </div>
          <div className="space-y-1">
            <label htmlFor="wf-description" className={labelClass}>Description</label>
            <input id="wf-description" value={description} onChange={(e) => setDescription(e.target.value)} maxLength={300} className={field} />
          </div>
          {schemaText === null ? (
            <div className="space-y-1">
              <label htmlFor="wf-input-description" className={labelClass}>What it is given</label>
              <input id="wf-input-description" value={inputDescription} onChange={(e) => setInputDescription(e.target.value)} maxLength={300} className={field} />
            </div>
          ) : (
            <div className="sm:col-span-2">
              <TextField id="wf-input-schema" label="Input schema" rows={6} value={schemaText} onChange={setSchemaText} help="The JSON Schema object of the workflow's input." />
            </div>
          )}
        </section>

        <section aria-labelledby="wf-steps-title" className="space-y-3">
          <h2 id="wf-steps-title" className="text-title font-medium text-foreground">Steps</h2>
          <p className="text-caption text-muted-foreground">Steps run in order. A parallel step runs its branches together and the next step joins them; a loop repeats its body; approval and input steps wait for a person.</p>
          {rows.length === 0 ? <p className="rounded-md border border-dashed border-border p-3 text-label text-muted-foreground">No steps yet. Add one below, or describe the workflow above.</p> : null}
          {rows.map((row, index) => {
            const own = problems.byStep[row.id];
            const rowSteps = steps;
            return (
              <fieldset key={row.key} aria-invalid={own ? true : undefined} className={`space-y-3 rounded-md border bg-card p-3 ${own ? "border-destructive/60" : "border-border"}`}>
                <legend className="px-1 text-label font-medium text-foreground">{`Step ${stepNumber(index)} · ${KIND_LABELS[row.kind === "json" ? row.stepKind : row.kind]}`}</legend>
                <div className="flex items-end gap-2">
                  <div className="min-w-0 flex-1 space-y-1">
                    <label htmlFor={`${row.key}-id`} className={labelClass}>Step id</label>
                    <input id={`${row.key}-id`} value={row.id} onChange={(e) => patchRow(row.key, { id: e.target.value })} maxLength={32} spellCheck={false} className={`${field} font-mono`} />
                  </div>
                  <IconButton label={`Move step ${stepNumber(index)} up`} onClick={() => move(index, -1)} disabled={index === 0} icon={<ArrowUp strokeWidth={ICON_STROKE_WIDTH} />} />
                  <IconButton label={`Move step ${stepNumber(index)} down`} onClick={() => move(index, 1)} disabled={index === rows.length - 1} icon={<ArrowDown strokeWidth={ICON_STROKE_WIDTH} />} />
                  <IconButton label={`Remove step ${stepNumber(index)}`} onClick={() => setRows((all) => all.filter((r) => r.key !== row.key))} icon={<Trash2 strokeWidth={ICON_STROKE_WIDTH} />} />
                </div>

                {row.kind === "agent" ? (
                  <>
                    <AgentSelect id={`${row.key}-agent`} value={row.agent} onChange={(agent) => patchRow(row.key, { agent })} options={options.agents} agents={agents} />
                    <PromptField id={`${row.key}-prompt`} value={row.prompt} onChange={(prompt) => patchRow(row.key, { prompt })} placeholders={placeholdersFor(rowSteps, index)} />
                  </>
                ) : null}

                {row.kind === "tool" ? (
                  <>
                    <div className="space-y-1">
                      <label htmlFor={`${row.key}-tool`} className={labelClass}>Tool</label>
                      <Select id={`${row.key}-tool`} value={row.tool} onValueChange={(v) => patchRow(row.key, { tool: v })} className={field}>
                        <option value="">Choose a tool</option>
                        {toolOptions(options.tools)}
                        {row.tool && !options.tools.some((t) => t.id === row.tool) ? <option value={row.tool}>{row.tool} (not available)</option> : null}
                      </Select>
                    </div>
                    <div className="space-y-1">
                      <label htmlFor={`${row.key}-params`} className={labelClass}>Parameters</label>
                      <textarea id={`${row.key}-params`} value={row.paramsText} onChange={(e) => patchRow(row.key, { paramsText: e.target.value })} rows={3} spellCheck={false} placeholder='{"text": "{{previous}}"}' className={`${field} font-mono`} />
                      <p className="text-caption text-muted-foreground">A JSON object. A value that uses a placeholder is exactly that placeholder: {placeholdersFor(rowSteps, index).join(", ")}.</p>
                      <Problems messages={paramErrors[row.key] ? [paramErrors[row.key]] : undefined} />
                    </div>
                  </>
                ) : null}

                {row.kind === "mcp_tool" ? (
                  <McpToolFields row={row} servers={options.mcp_servers ?? []} placeholders={placeholdersFor(rowSteps, index)} error={paramErrors[row.key]} onChange={(patch) => patchRow(row.key, patch as Partial<WfRow>)} />
                ) : null}

                {row.kind === "workflow" ? (
                  <>
                    <div className="space-y-1">
                      <label htmlFor={`${row.key}-workflow`} className={labelClass}>Workflow</label>
                      <Select id={`${row.key}-workflow`} value={row.workflow} onValueChange={(v) => patchRow(row.key, { workflow: v } as Partial<WfRow>)} className={field}>
                        <option value="">Choose a workflow</option>
                        {(options.workflows ?? []).map((w) => <option key={w.id} value={w.id}>{w.name} ({w.id}) · v{w.published_version}</option>)}
                        {row.workflow && !(options.workflows ?? []).some((w) => w.id === row.workflow) ? <option value={row.workflow}>{row.workflow} (not available)</option> : null}
                      </Select>
                    </div>
                    <div className="space-y-1">
                      <label htmlFor={`${row.key}-params`} className={labelClass}>Input</label>
                      <textarea id={`${row.key}-params`} value={row.paramsText} onChange={(e) => patchRow(row.key, { paramsText: e.target.value } as Partial<WfRow>)} rows={3} spellCheck={false} placeholder='{"topic": "{{input}}"}' className={`${field} font-mono`} />
                      <p className="text-caption text-muted-foreground">A JSON object for that workflow&apos;s input. A value that uses a placeholder is exactly that placeholder: {placeholdersFor(rowSteps, index).join(", ")}.</p>
                      <Problems messages={paramErrors[row.key] ? [paramErrors[row.key]] : undefined} />
                    </div>
                  </>
                ) : null}

                {row.kind === "sleep" ? (
                  <div className="grid gap-3 sm:grid-cols-[minmax(0,12rem)_minmax(0,1fr)]">
                    <div className="space-y-1">
                      <label htmlFor={`${row.key}-mode`} className={labelClass}>Wait</label>
                      <Select id={`${row.key}-mode`} value={row.mode} onValueChange={(v) => patchRow(row.key, { mode: v === "until" ? "until" : "duration", value: "" } as Partial<WfRow>)} className={field}>
                        <option value="duration">For a duration</option>
                        <option value="until">Until a time</option>
                      </Select>
                    </div>
                    <div className="space-y-1">
                      <label htmlFor={`${row.key}-value`} className={labelClass}>{row.mode === "until" ? "Time" : "Duration"}</label>
                      <input id={`${row.key}-value`} value={row.value} onChange={(e) => patchRow(row.key, { value: e.target.value } as Partial<WfRow>)} spellCheck={false} aria-describedby={`${row.key}-value-help`} className={`${field} font-mono`} />
                      <p id={`${row.key}-value-help`} className="text-caption text-muted-foreground">
                        {row.mode === "until"
                          ? "A time with an offset, such as 2026-12-01T09:00:00+08:00 (at most 30 days ahead), or one placeholder."
                          : "ISO 8601, such as PT30M or P3D, or a number of seconds (1 second to 30 days), or one placeholder."}
                      </p>
                      <Problems messages={paramErrors[row.key] ? [paramErrors[row.key]] : undefined} />
                    </div>
                  </div>
                ) : null}

                {row.kind === "foreach" ? (
                  <>
                    <TextField id={`${row.key}-items`} label="Items" value={row.items} onChange={(items) => patchRow(row.key, { items } as Partial<WfRow>)} help={'The list: one placeholder such as {{previous}}, or {"$ref": "input.items"}.'} />
                    <TextField id={`${row.key}-max`} label="Most items" value={row.maxItems} onChange={(maxItems) => patchRow(row.key, { maxItems } as Partial<WfRow>)} help="A longer list fails the step (1 to 1000)." />
                    <TextField id={`${row.key}-body`} label="Body" rows={6} value={row.bodyText} onChange={(bodyText) => patchRow(row.key, { bodyText } as Partial<WfRow>)} help={BODY_HELP} />
                    <Problems messages={paramErrors[row.key] ? [paramErrors[row.key]] : undefined} />
                  </>
                ) : null}

                {row.kind === "loop" ? (
                  <>
                    <div className="space-y-1">
                      <label htmlFor={`${row.key}-mode`} className={labelClass}>Repeat</label>
                      <Select id={`${row.key}-mode`} value={row.mode} onValueChange={(v) => patchRow(row.key, { mode: v === "while" ? "while" : "until" } as Partial<WfRow>)} className={field}>
                        <option value="until">Until the condition holds</option>
                        <option value="while">While the condition holds</option>
                      </Select>
                    </div>
                    <TextField id={`${row.key}-condition`} label="Condition" rows={4} value={row.conditionText} onChange={(conditionText) => patchRow(row.key, { conditionText } as Partial<WfRow>)} help={'{"op": "eq|ne|gt|lt|contains|exists", "left": ..., "right": ...}'} />
                    <TextField id={`${row.key}-max`} label="Most rounds" value={row.maxIterations} onChange={(maxIterations) => patchRow(row.key, { maxIterations } as Partial<WfRow>)} help="1 to 1000." />
                    <TextField id={`${row.key}-body`} label="Body" rows={6} value={row.bodyText} onChange={(bodyText) => patchRow(row.key, { bodyText } as Partial<WfRow>)} help={BODY_HELP} />
                    <Problems messages={paramErrors[row.key] ? [paramErrors[row.key]] : undefined} />
                  </>
                ) : null}

                {row.kind === "approval" || row.kind === "input" ? (
                  <>
                    <TextField id={`${row.key}-prompt`} label="Question" rows={2} value={row.prompt} onChange={(prompt) => patchRow(row.key, { prompt } as Partial<WfRow>)} help={row.kind === "approval" ? "What the person is asked to approve." : "What the person is asked for."} />
                    <TextField id={`${row.key}-timeout`} label="Time to answer" value={row.timeout} onChange={(timeout) => patchRow(row.key, { timeout } as Partial<WfRow>)} help="ISO 8601 such as P1D, or seconds (at most 90 days)." />
                    {row.kind === "input" ? (
                      <TextField id={`${row.key}-schema`} label="Answer schema" rows={5} value={row.schemaText} onChange={(schemaText) => patchRow(row.key, { schemaText } as Partial<WfRow>)} help="A JSON Schema object the answer must fit." />
                    ) : null}
                    <Problems messages={paramErrors[row.key] ? [paramErrors[row.key]] : undefined} />
                  </>
                ) : null}

                {row.kind === "todo" ? (
                  <p className="rounded-md border border-warning/40 bg-warning/10 p-2 text-label text-warning-text">
                    Not converted: <code>{row.step.source_node_type}</code> (<code>{row.step.reason}</code>). The workflow can be saved but cannot be published while this item is open. Remove this step and add the steps that replace it.
                  </p>
                ) : null}

                {row.kind === "json" ? (
                  <>
                    <TextField id={`${row.key}-json`} label="Step (JSON)" rows={6} value={row.text} onChange={(text) => patchRow(row.key, { text } as Partial<WfRow>)} help="This step has no form fields; edit it as JSON." />
                    <Problems messages={paramErrors[row.key] ? [paramErrors[row.key]] : undefined} />
                  </>
                ) : null}

                {row.kind === "parallel" ? (
                  <div className="space-y-3">
                    {row.branches.map((branch, b) => (
                      <div key={branch.key} className={`space-y-2 rounded-md border bg-surface p-3 ${problems.byStep[branch.id] ? "border-destructive/60" : "border-border"}`}>
                        <div className="flex items-end gap-2">
                          <div className="min-w-0 flex-1 space-y-1">
                            <label htmlFor={`${branch.key}-id`} className={labelClass}>{`Branch ${b + 1} id`}</label>
                            <input id={`${branch.key}-id`} value={branch.id} onChange={(e) => patchBranch(row.key, branch.key, { id: e.target.value })} maxLength={32} spellCheck={false} className={`${field} font-mono`} />
                          </div>
                          <IconButton label={`Remove branch ${b + 1} of step ${stepNumber(index)}`} disabled={row.branches.length <= MIN_BRANCHES} onClick={() => patchRow(row.key, { branches: row.branches.filter((x) => x.key !== branch.key) } as Partial<WfRow>)} icon={<Trash2 strokeWidth={ICON_STROKE_WIDTH} />} />
                        </div>
                        {branch.text === undefined ? (
                          <>
                            <AgentSelect id={`${branch.key}-agent`} value={branch.agent} onChange={(agent) => patchBranch(row.key, branch.key, { agent })} options={options.agents} agents={agents} label={`Branch ${b + 1} agent`} />
                            <PromptField id={`${branch.key}-prompt`} value={branch.prompt} onChange={(prompt) => patchBranch(row.key, branch.key, { prompt })} placeholders={placeholdersFor(rowSteps, index)} />
                          </>
                        ) : (
                          <>
                            <TextField id={`${branch.key}-json`} label={`Branch ${b + 1} (JSON)`} rows={4} value={branch.text} onChange={(text) => patchBranch(row.key, branch.key, { text })} />
                            <Problems messages={paramErrors[branch.key] ? [paramErrors[branch.key]] : undefined} />
                          </>
                        )}
                        <Problems messages={problems.byStep[branch.id]} />
                      </div>
                    ))}
                    <Button
                      variant="secondary"
                      size="sm"
                      disabled={row.branches.length >= MAX_BRANCHES}
                      onClick={() => {
                        const id = nextStepId(rowSteps, "branch");
                        patchRow(row.key, { branches: [...row.branches, { key: `${row.key}-b${row.branches.length + 1}-${id}`, id, agent: defaultAgent, prompt: "{{input}}" }] } as Partial<WfRow>);
                      }}
                    >
                      <Plus strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />Add branch
                    </Button>
                  </div>
                ) : null}
                <Problems messages={own} />
              </fieldset>
            );
          })}
          <div className="flex flex-wrap gap-2">
            {ADDABLE.map((kind) => (
              <Button key={kind} variant="secondary" size="sm" disabled={rows.length >= MAX_WORKFLOW_STEPS} onClick={() => addRow(kind)}>
                <Plus strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />{`Add ${kind} step`}
              </Button>
            ))}
            {rows.length >= MAX_WORKFLOW_STEPS ? <p className="self-center text-caption text-muted-foreground">A workflow has at most {MAX_WORKFLOW_STEPS} steps.</p> : null}
          </div>
        </section>
      </fieldset>

      <section aria-labelledby="wf-preview-title" className="space-y-2">
        <h2 id="wf-preview-title" className="text-title font-medium text-foreground">Preview</h2>
        <div data-testid="workflow-preview" className="h-80 overflow-hidden rounded-md border border-border bg-background">
          {steps.length === 0 ? (
            <p className="p-3 text-label text-muted-foreground">Add a step to see the workflow as a graph.</p>
          ) : (
            <WorkflowCanvas spec={preview.spec} />
          )}
        </div>
      </section>

      {problems.general.length > 0 || formErrors.length > 0 ? (
        <div role="alert" className={`${alertClass} space-y-1`}>
          {[...formErrors, ...problems.general].map((m) => <p key={m}>{m}</p>)}
        </div>
      ) : null}

      {conflict ? (
        <div data-testid="workflow-version-conflict" className="space-y-2 rounded-md border border-warning/40 bg-warning/10 p-3 text-label text-warning-text">
          <p>
            {conflict.kind === "draft"
              ? "This workflow's draft changed since the form was loaded. Saving over it replaces that draft with this form."
              : `${conflict.latest !== null ? `This workflow is now at version ${conflict.latest}; this form was last saved against version ${version ?? "none"}.` : "This workflow changed since the form was loaded."} Saving again replaces that version's draft with this form.`}
          </p>
          <div className="flex flex-wrap gap-2">
            {onReload ? <Button variant="secondary" size="sm" onClick={onReload}>Reload the latest</Button> : null}
            {conflict.kind === "draft" && conflict.revision !== null ? <Button variant="secondary" size="sm" onClick={saveOver}>Save over it</Button> : null}
            {conflict.kind === "version" && conflict.latest !== null ? <Button variant="secondary" size="sm" onClick={saveOver}>{`Save over version ${conflict.latest}`}</Button> : null}
          </div>
        </div>
      ) : null}

      {mayPublish ? <PublishAgentsChoice agents={draftAgents} checked={publishAgents} onChange={setPublishAgents} disabled={saving !== null} /> : null}

      <div className="flex flex-wrap items-center gap-2">
        {maySave ? (
          <Button variant="secondary" onClick={() => void save(false)} disabled={saving !== null}>{saving === "draft" ? "Saving…" : "Save draft"}</Button>
        ) : null}
        {mayPublish ? (
          <Button onClick={() => void save(true)} disabled={saving !== null}>{saving === "publish" ? "Publishing…" : "Save and go live"}</Button>
        ) : null}
      </div>

      {readOnly ? null : existing ? (
        maySave && mayPublish ? null : <PermissionNotice kind="workflow" id={existing} actions={EDIT_ACTIONS} />
      ) : mayCreate ? null : <PermissionNotice kind="workflow" id={null} actions={CREATE_ACTION} />}

      {saved ? (
        <div className="space-y-2" aria-live="polite">
          <p className="text-label text-foreground">
            {saved.published ? `Live as version ${saved.version}.` : "Saved as a draft. Nothing that is running changed."}
          </p>
          {saved.published_agents?.length ? (
            <p className="text-label text-foreground">
              Also published:{" "}
              {saved.published_agents.map((a, i) => (
                <React.Fragment key={a.agent_id}>
                  {i > 0 ? ", " : null}
                  <Link href={routes.agentTab(a.agent_id, "editor")} className="underline underline-offset-4">{a.name} v{a.version}</Link>
                </React.Fragment>
              ))}
            </p>
          ) : null}
          <PublishWarnings warnings={[...saved.warnings, ...(saved.published_agents ?? []).flatMap((a) => (a.warnings ?? []).map((w) => ({ ...w, message: `${a.name}: ${w.message}` })))]} />
        </div>
      ) : null}

      {saved?.published ? <ScheduleBlock workflowId={saved.workflow_id} /> : null}
    </div>
  );
}

/** The input schema typed as JSON (null text: none of its own). */
function parseSchema(text: string | null): { schema: Record<string, unknown> | null; error: string | null } {
  if (text === null) return { schema: null, error: null };
  try {
    const parsed: unknown = JSON.parse(text);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return { schema: parsed as Record<string, unknown>, error: null };
    return { schema: null, error: "Input schema must be a JSON object." };
  } catch {
    return { schema: null, error: "Input schema: this is not valid JSON." };
  }
}

/** A schedule for the workflow just put live (the round 2 schedules API): it runs the latest version on a cron. */
function ScheduleBlock({ workflowId }: { workflowId: string }) {
  const [name, setName] = useState("");
  const [cron, setCron] = useState("0 9 * * *");
  const [timezone, setTimezone] = useState(browserTimezone);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [created, setCreated] = useState<WorkflowSchedule | null>(null);

  const create = async (event: React.FormEvent) => {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      setCreated(await createSchedule(workflowId, { name: name.trim(), cron: cron.trim(), timezone: timezone.trim(), input: { input } }));
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "Failed to create the schedule");
    } finally {
      setBusy(false);
    }
  };

  return (
    <form onSubmit={create}>
      <fieldset className="space-y-3 rounded-md border border-border bg-card p-3">
        <legend className="px-1 text-label font-medium text-foreground">Schedule</legend>
        <p className="text-caption text-muted-foreground">Run the live version on a cron. You can pause or change it later on the workflow&apos;s Schedules page.</p>
        <div className="grid gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <label htmlFor="wf-schedule-name" className={labelClass}>Name</label>
            <input id="wf-schedule-name" value={name} onChange={(e) => setName(e.target.value)} maxLength={100} className={field} />
          </div>
          <div className="space-y-1">
            <label htmlFor="wf-schedule-cron" className={labelClass}>Cron</label>
            <input id="wf-schedule-cron" value={cron} onChange={(e) => setCron(e.target.value)} spellCheck={false} aria-describedby="wf-schedule-cron-preview" className={`${field} font-mono`} />
            <p id="wf-schedule-cron-preview" className="text-caption text-muted-foreground">{cronPreview(cron)}</p>
          </div>
          <div className="space-y-1">
            <label htmlFor="wf-schedule-timezone" className={labelClass}>Timezone</label>
            <input id="wf-schedule-timezone" value={timezone} onChange={(e) => setTimezone(e.target.value)} spellCheck={false} className={field} />
          </div>
          <div className="space-y-1">
            <label htmlFor="wf-schedule-input" className={labelClass}>Input</label>
            <input id="wf-schedule-input" value={input} onChange={(e) => setInput(e.target.value)} className={field} />
          </div>
        </div>
        {error ? <p role="alert" className={alertClass}>{error}</p> : null}
        {created ? <p className="text-label text-success-text">{`Schedule "${created.name}" created.`}{created.next_fire_at ? ` Next run ${created.next_fire_at}.` : ""}</p> : null}
        <Button type="submit" variant="secondary" disabled={busy || !name.trim() || !cron.trim()}>{busy ? "Creating…" : "Create schedule"}</Button>
      </fieldset>
    </form>
  );
}
