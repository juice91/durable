"use client";

/**
 * Import an n8n or Dify file: choose it, read the conversion report, confirm its secrets and e-mail inputs, then
 * create drafts after attesting the right to use the file. Nothing is published, scheduled or triggered. Tokens only.
 */
import Link from "next/link";
import React, { useCallback, useEffect, useId, useRef, useState } from "react";
import { PermissionNotice } from "@/components/access/PermissionNotice";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { formatDateTime } from "@/components/approvals/ApprovalCard";
import { useCan } from "@/lib/permissions";
import { routes } from "@/lib/routes";
import { listSecrets } from "@/lib/secrets";
import { ImportConfirm, secretProblem, type SecretDraft } from "./ImportConfirm";
import {
  ASK_LABEL, askArchitect, codeText, createImport, getImportResolution, listImports, MAX_IMPORT_BYTES, OUTCOME_TEXT, previewImport, WARNING_TEXT,
  type CreatedImport, type ImportFile, type ImportPreview, type PastImport,
} from "@/lib/workflowImports";

const alertClass = "rounded-md border border-destructive/30 bg-destructive/10 p-2 text-label text-destructive-text";
const link = "font-medium text-foreground underline underline-offset-4";
const card = "min-w-0 space-y-3 rounded-md border border-border bg-card p-4";
const CREATE_ACTION = ["create"] as const;

interface Asked {
  workflow_id: string;
  name: string;
  error: string | null;
}

function Listed({ title, lines }: { title: string; lines: React.ReactNode[] }) {
  if (lines.length === 0) return null;
  return (
    <div className="space-y-1">
      <h3 className="text-label font-semibold text-foreground">{title}</h3>
      <ul className="list-inside list-disc space-y-0.5 text-label text-foreground">
        {lines.map((line, i) => <li key={i} className="break-words">{line}</li>)}
      </ul>
    </div>
  );
}

function Report({ preview }: { preview: ImportPreview }) {
  const { report } = preview;
  const mono = (text: string) => <span className="font-mono">{text}</span>;
  return (
    <section aria-label="Conversion report" className={card}>
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-title font-semibold text-foreground">Conversion report</h2>
        <Badge>{OUTCOME_TEXT[report.outcome]}</Badge>
        <Badge>{preview.source.format}</Badge>
      </div>
      <Listed title="Drafts to create" lines={[
        ...preview.workflows.map((w) => `Workflow: ${w.name} (${w.steps.length} step${w.steps.length === 1 ? "" : "s"})`),
        ...preview.agents.map((a) => `Agent: ${a.name}`),
      ]} />
      <Listed title="Open items (publishing is refused until they are replaced)" lines={report.open_items.map((item) => (
        <React.Fragment key={item.step_id}>{mono(item.step_id)}: {codeText(item.code)} ({mono(item.source_node_type)})</React.Fragment>
      ))} />
      <Listed title="Secrets to store" lines={report.required_secrets.map((s) => <React.Fragment key={s.reference}>{mono(s.reference)}: {s.hint}</React.Fragment>)} />
      <Listed title="Inputs for e-mail addresses" lines={(report.email_inputs ?? []).map((e) => (
        <React.Fragment key={e.key}>{mono(e.input)}: from {mono(e.source_node_type)}{e.step_id ? <> at {mono(e.step_id)}</> : null}</React.Fragment>
      ))} />
      <Listed title="Connections to set up" lines={report.required_connections.map((c) => `${codeText(c.kind)}: ${c.service}`)} />
      <Listed title="Check these" lines={report.warnings.map((w, i) => (
        WARNING_TEXT[w.code]
          ? <React.Fragment key={i}>{w.step_id ? <>{mono(w.step_id)}: </> : null}{WARNING_TEXT[w.code]}</React.Fragment>
          : <React.Fragment key={i}>{codeText(w.code)}{w.detail ? <>: {mono(w.detail)}</> : null}{w.step_id ? <> at {mono(w.step_id)}</> : null}</React.Fragment>
      ))} />
      <Listed title="Suggested triggers (not created)" lines={preview.suggested} />
      {report.review.length > 0 ? (
        <p className="text-label text-warning-text">The agents&apos; instructions came from the file: read them before you publish.</p>
      ) : null}
    </section>
  );
}

function Result({ made }: { made: CreatedImport }) {
  return (
    <div role="status" className={`${card} text-label text-foreground`}>
      <p>Drafts were made. Nothing is live yet: finish the open items, publish each agent, then the workflow.</p>
      <Listed title="Secrets stored" lines={(made.secrets?.stored ?? []).map((name) => <span key={name} className="font-mono">{name}</span>)} />
      <Listed title="Secrets reused" lines={(made.secrets?.reused ?? []).map((name) => <span key={name} className="font-mono">{name}</span>)} />
      <Listed title="Secrets to store" lines={made.report.required_secrets.map((s) => <span key={s.reference} className="font-mono">{s.reference}</span>)} />
      <Listed title="Workflows" lines={made.workflows.map((w) => <Link key={w.workflow_id} href={routes.workflow(w.workflow_id)} className={link}>{w.name}</Link>)} />
      <Listed title="Agents" lines={made.agents.map((a) => <Link key={a.agent_id} href={routes.agentEditor(a.agent_id)} className={link}>{a.name}</Link>)} />
    </div>
  );
}

export function WorkflowImport() {
  const id = useId();
  const mayCreate = useCan("workflow", null, "create");
  const [file, setFile] = useState<ImportFile | null>(null);
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [made, setMade] = useState<CreatedImport | null>(null);
  const [attest, setAttest] = useState(false);
  const [source, setSource] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [past, setPast] = useState<PastImport[]>([]);
  const [complete, setComplete] = useState(false);
  const [asked, setAsked] = useState<Asked[]>([]);
  const [drafts, setDrafts] = useState<Record<string, SecretDraft>>({});
  const [taken, setTaken] = useState<ReadonlySet<string>>(new Set());
  const [defaults, setDefaults] = useState<ReadonlySet<string>>(new Set());
  const chosen = useRef(0);

  const loadPast = useCallback(async (signal?: AbortSignal) => {
    try {
      const found = await listImports(signal);
      if (!signal?.aborted) setPast(found);
    } catch {
      // The list is a convenience: importing works without it.
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void loadPast(controller.signal);
    return () => controller.abort();
  }, [loadPast]);

  const choose = async (picked: File | undefined) => {
    if (!picked) return;
    const turn = ++chosen.current;
    setFile(null);
    setPreview(null);
    setMade(null);
    setAsked([]);
    setComplete(false);
    setAttest(false);
    setError(null);
    setDrafts({});
    setDefaults(new Set());
    if (picked.size > MAX_IMPORT_BYTES) {
      setError("The file is larger than 2 MiB.");
      return;
    }
    setBusy(true);
    try {
      const next = { content: await picked.text(), file_name: picked.name.slice(0, 255) };
      const found = await previewImport(next);
      if (turn !== chosen.current) return;
      setDrafts(Object.fromEntries(found.secrets.map((s) => [s.key, { key: s.key, name: s.name, save: false }])));
      setFile(next);
      setPreview(found);
      if (found.secrets.length > 0 && found.can_store_secrets) {
        // Without the list the server still refuses a taken name.
        const names = await listSecrets().then((all) => all.map((s) => s.name), () => []);
        if (turn === chosen.current) setTaken(new Set(names));
      }
    } catch (reason: unknown) {
      if (turn === chosen.current) setError(reason instanceof Error ? reason.message : "Could not read the file.");
    } finally {
      if (turn === chosen.current) setBusy(false);
    }
  };

  const ticked = preview?.can_store_secrets ? Object.values(drafts).filter((d) => d.save) : [];
  const unfit = ticked.some((d) => secretProblem(d, taken) !== null);

  /** The reports whose workflows the Architect can be asked about: open steps, secrets or connections. */
  const askable = preview !== null && preview.workflows.length > 0 && (
    preview.report.open_items.length + preview.report.required_secrets.length + preview.report.required_connections.length > 0);

  const askAbout = async (workflows: CreatedImport["workflows"]) => {
    const answers = await Promise.all(workflows.map(async (w): Promise<Asked | null> => {
      try {
        if ((await getImportResolution(w.workflow_id)).open_items.length === 0) return null;
        await askArchitect(w.workflow_id, complete);
        return { workflow_id: w.workflow_id, name: w.name, error: null };
      } catch (reason: unknown) {
        return { workflow_id: w.workflow_id, name: w.name, error: reason instanceof Error ? reason.message : "Could not ask the Architect." };
      }
    }));
    setAsked(answers.filter((a): a is Asked => a !== null));
  };

  const create = async (ask = false) => {
    if (!file || !preview || !attest || busy || unfit) return;
    setBusy(true);
    setError(null);
    try {
      const result = await createImport(file, source.trim(), {
        session_id: preview.session_id,
        secrets: ticked.map(({ key, name, reuse, value }) => ({ key, name, ...(reuse ? { reuse } : value ? { value } : {}) })),
        email_defaults: [...defaults],
      });
      setMade(result);
      setDrafts({}); // what was typed is not kept
      void loadPast();
      if (ask) await askAbout(result.workflows);
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "Could not create the drafts.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      {mayCreate ? null : <PermissionNotice kind="workflow" id={null} actions={CREATE_ACTION} />}
      <div className={card}>
        <label htmlFor={`${id}-file`} className="block text-label font-semibold text-foreground">Workflow file</label>
        <p id={`${id}-hint`} className="text-caption text-muted-foreground">
          An n8n workflow (JSON) or a Dify app (YAML), at most 2 MiB. Reading it creates nothing, and the file is not stored.
        </p>
        <input
          id={`${id}-file`}
          type="file"
          accept=".json,.yml,.yaml"
          aria-describedby={`${id}-hint`}
          className="block max-w-full text-label text-foreground"
          onChange={(event) => {
            void choose(event.target.files?.[0]);
            event.target.value = "";
          }}
        />
        {busy && !preview ? <p aria-busy="true" className="text-label text-muted-foreground">Reading the file…</p> : null}
      </div>
      {error ? <p role="alert" className={alertClass}>{error}</p> : null}
      {preview ? <Report preview={preview} /> : null}
      {made ? <Result made={made} /> : null}
      {asked.length > 0 ? (
        <div role="status" className={`${card} text-label text-foreground`}>
          <ul className="space-y-1">
            {asked.map((a) => (
              <li key={a.workflow_id} className="break-words">
                {a.error ? <>The Architect was not asked about {a.name}: {a.error}</> : <>The Architect is working on <Link href={routes.workflow(a.workflow_id)} className={link}>{a.name}</Link>: its outcomes appear on that page.</>}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      {preview && !made && mayCreate ? (
        <ImportConfirm preview={preview} drafts={drafts} taken={taken} defaults={defaults}
          onSecret={(draft) => setDrafts((all) => ({ ...all, [draft.key]: draft }))}
          onDefault={(key, on) => setDefaults((all) => new Set(on ? [...all, key] : [...all].filter((k) => k !== key)))} />
      ) : null}
      {preview && !made && mayCreate ? (
        <div className={card}>
          <label htmlFor={`${id}-source`} className="block text-label text-foreground">Where the file came from (optional)</label>
          <input
            id={`${id}-source`}
            type="url"
            value={source}
            maxLength={2000}
            onChange={(event) => setSource(event.target.value)}
            className="w-full rounded-md border border-border bg-surface px-2 py-1 text-body text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring"
          />
          <label className="flex items-start gap-2 text-label text-foreground">
            <input type="checkbox" checked={attest} onChange={(event) => setAttest(event.target.checked)} />
            <span>I may use this file: I wrote it, or its licence or author allows it.</span>
          </label>
          <div className="flex flex-wrap items-center gap-2">
            <Button variant="primary" disabled={!attest || busy || unfit} onClick={() => void create()}>
              {busy ? "Making drafts…" : "Create drafts"}
            </Button>
            {askable ? (
              <Button variant="secondary" disabled={!attest || busy || unfit} aria-describedby={`${id}-ask`} onClick={() => void create(true)}>
                {ASK_LABEL}
              </Button>
            ) : null}
          </div>
          {askable ? (
            <>
              <p id={`${id}-ask`} className="text-caption text-muted-foreground">
                Creates the drafts, then the Architect works on each workflow&apos;s open items. It saves a new draft, keeps the imported one for comparison and publishes nothing.
              </p>
              <label className="flex items-start gap-2 text-label text-foreground">
                <input type="checkbox" checked={complete} onChange={(event) => setComplete(event.target.checked)} />
                <span>Let it install catalog MCP servers to complete the import (each install asks you)</span>
              </label>
            </>
          ) : null}
        </div>
      ) : null}
      {past.length > 0 ? (
        <section aria-label="Past imports" className={card}>
          <h2 className="text-title font-semibold text-foreground">Past imports</h2>
          <ul className="divide-y divide-border text-label text-foreground">
            {past.map((item) => (
              <li key={item.id} className="flex flex-wrap items-center gap-2 py-1">
                <span className="min-w-0 break-all font-mono">{item.file_name}</span>
                <Badge>{item.format}</Badge>
                <span className="text-muted-foreground">{formatDateTime(item.created_at)}</span>
                {item.workflow_ids.map((workflowId, i) => (
                  <Link key={workflowId} href={routes.workflow(workflowId)} className={link}>
                    Workflow{item.workflow_ids.length > 1 ? ` ${i + 1}` : ""}
                  </Link>
                ))}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </>
  );
}
