"use client";

/**
 * The built-in workflow templates as cards. "Use" copies one into the tenant as drafts and says what is left to do:
 * nothing is published, scheduled or triggered, and no secret is created. Tokens only.
 */
import Link from "next/link";
import React, { useCallback, useEffect, useState } from "react";
import { PermissionNotice } from "@/components/access/PermissionNotice";
import { EmptyState } from "@/components/shared/EmptyState";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { Skeleton } from "@/components/ui/Skeleton";
import { useCan } from "@/lib/permissions";
import { routes } from "@/lib/routes";
import { listWorkflowTemplates, missingText, applyWorkflowTemplate, type UsedTemplate, type WorkflowTemplate } from "@/lib/workflowTemplates";

const alertClass = "rounded-md border border-destructive/30 bg-destructive/10 p-2 text-label text-destructive-text";
const link = "font-medium text-foreground underline underline-offset-4";
const CREATE_ACTION = ["create"] as const;

function Result({ used }: { used: UsedTemplate }) {
  return (
    <div role="status" className="space-y-2 rounded-md border border-border bg-surface p-3 text-label text-foreground">
      <p>Drafts were made. Nothing is live yet: publish each agent, then the workflow.</p>
      <p><Link href={routes.workflow(used.workflow_id)} className={link}>Open the workflow draft</Link></p>
      {used.agents.length > 0 ? (
        <p>
          Agents:{" "}
          {used.agents.map((agent, i) => (
            <React.Fragment key={agent.agent_id}>
              {i > 0 ? ", " : null}
              <Link href={routes.agentEditor(agent.agent_id)} className={link}>{agent.name}</Link>
            </React.Fragment>
          ))}
        </p>
      ) : null}
      {used.secrets.length > 0 ? <p>Secrets to store: {used.secrets.map((s) => s.name).join(", ")}.</p> : null}
      {used.setup.length > 0 ? <ul className="list-inside list-disc space-y-0.5">{used.setup.map((line) => <li key={line}>{line}</li>)}</ul> : null}
    </div>
  );
}

function TemplateCard({ template, mayCreate }: { template: WorkflowTemplate; mayCreate: boolean }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [used, setUsed] = useState<UsedTemplate | null>(null);

  const use = async () => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      setUsed(await applyWorkflowTemplate(template.id));
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "Could not use the template.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <li className="flex min-w-0 flex-col gap-3 rounded-md border border-border bg-card p-4">
      <h2 className="text-title font-semibold text-foreground">{template.title}</h2>
      <p className="text-body text-muted-foreground">{template.summary}</p>
      <div className="flex flex-wrap gap-1">{template.shows.map((item) => <Badge key={item}>{item}</Badge>)}</div>
      {template.secrets.length > 0 ? (
        <dl className="text-caption text-muted-foreground">
          {template.secrets.map((secret) => (
            <div key={secret.name}>
              <dt className="inline font-mono text-foreground">{secret.name}</dt>
              <dd className="inline">: {secret.purpose}</dd>
            </div>
          ))}
        </dl>
      ) : null}
      {template.available ? null : <p className="text-label text-warning-text">Not available here: {missingText(template.missing)}.</p>}
      {error ? <p role="alert" className={alertClass}>{error}</p> : null}
      {used ? <Result used={used} /> : null}
      {mayCreate ? (
        <div className="mt-auto">
          <Button variant="secondary" aria-label={`Use ${template.title}`} disabled={busy || !template.available} onClick={() => void use()}>
            {busy ? "Making drafts…" : used ? "Use again" : "Use template"}
          </Button>
        </div>
      ) : null}
    </li>
  );
}

export function WorkflowTemplates() {
  const [templates, setTemplates] = useState<WorkflowTemplate[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const mayCreate = useCan("workflow", null, "create");

  const load = useCallback(async (signal?: AbortSignal) => {
    setError(null);
    try {
      const found = await listWorkflowTemplates(signal);
      if (!signal?.aborted) setTemplates(found);
    } catch (reason: unknown) {
      if (!signal?.aborted) setError(reason instanceof Error ? reason.message : "Failed to load the templates");
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  if (error) {
    return (
      <div role="alert" className={`${alertClass} flex items-center justify-between gap-2`}>
        <span>{error}</span>
        <Button size="sm" onClick={() => void load()}>Retry</Button>
      </div>
    );
  }
  if (templates === null) return <div className="space-y-3" aria-busy="true"><Skeleton className="h-8 w-64" /><Skeleton className="h-48 w-full" /></div>;
  if (templates.length === 0) return <EmptyState title="No templates" description="This platform ships no workflow templates." />;
  return (
    <>
      {mayCreate ? null : <PermissionNotice kind="workflow" id={null} actions={CREATE_ACTION} />}
      <ul className="grid gap-3" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 20rem), 1fr))" }}>
        {templates.map((template) => <TemplateCard key={template.id} template={template} mayCreate={mayCreate} />)}
      </ul>
    </>
  );
}
