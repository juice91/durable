"use client";

import { usePermissions } from "@/lib/permissions";
import React, { Suspense, useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { subjectLabel } from "@/lib/subjects";
import { useParams, useRouter, useSearchParams } from "next/navigation";
import { api, ApiError, type Agent } from "@/lib/api";
import { listTools, type ToolDefinition } from "@/lib/tools";
import { StepDefinitionPanel, type StepAgentInfo } from "@/components/workflows/StepDefinitionPanel";
import { buildWorkflowGraph } from "@/lib/workflowGraph";
import { getWorkflow, listWorkflows, listWorkflowVersions, type Workflow, type WorkflowStep, type WorkflowVersion } from "@/lib/workflows";
import { WorkflowCanvas, WorkflowStepList } from "@/components/workflows/WorkflowGraph";
import { WorkflowRunPanel } from "@/components/workflows/WorkflowRunPanel";
import { WorkflowRunHistory } from "@/components/workflows/WorkflowRunHistory";
import { formatDateTime } from "@/components/approvals/ApprovalCard";
import { cn } from "@/lib/cn";
import { PanelCard, useWorkflowLayout, WorkflowFloatingPanel } from "@/components/workflows/WorkflowFloatingPanel";
import { WorkflowArchivedBanner, WorkflowArchiveMenu } from "@/components/workflows/WorkflowArchiveMenu";
import { WorkflowDraftBar } from "@/components/workflows/WorkflowDraftBar";
import { EditInArchitectLink } from "@/components/workflows/EditInArchitectLink";
import { ImportResolutionPanel } from "@/components/workflows/ImportResolutionPanel";
import { WorkflowOpenItems } from "@/components/workflows/WorkflowOpenItems";
import { latestVersionOf } from "@/lib/workflowDraft";
import { StepExplanation } from "@/components/workflows/StepExplanation";
import { useWorkflowExplanation } from "@/lib/workflowExplanations";
import { WorkflowHeader } from "@/components/workflows/WorkflowHeader";
import { useCollapsedLoops } from "@/components/workflows/useCollapsedLoops";
import { TraceSheetHost } from "@/components/traces/TraceSheetHost";
import { routes } from "@/lib/routes";
import { parseWorkflowTab, WORKFLOW_TAB_PARAM, WORKFLOW_TRACE_TAB_PARAM } from "@/lib/routes/workflows";
import { Select } from "@/components/ui/Select";
import { AccessSection } from "@/components/access/AccessSection";
import { SecretsUsed } from "@/components/access/SecretsUsed";
import { PermissionNotice } from "@/components/access/PermissionNotice";
import { ResourceAccessPanel } from "@/components/access/ResourceAccessPanel";

/** How many runs the Graph tab's Recent runs card lists. */
const RECENT_RUNS = 5;

const selectClass =
  "h-7 rounded-md border border-input bg-surface px-2 text-label text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50";

/** The step with this id, anywhere in the spec (a loop's body included). */
function findStepById(spec: { steps: WorkflowStep[] } | null, id: string | null): WorkflowStep | null {
  if (!spec || !id) return null;
  const node = buildWorkflowGraph(spec as Parameters<typeof buildWorkflowGraph>[0]).nodes.find((n) => n.id === id);
  return node?.step ?? null;
}

/**
 * `/workflows/:id` (SL.14): tabs Graph (default) and Runs (`?tab=runs`); Traces is its own path.
 * Graph is a full-bleed canvas with the floating panel: Run, Recent runs and the step list.
 */
/** What "why can't I?" asks about on a workflow page. */
const WORKFLOW_ACTIONS = ["run", "edit", "publish"] as const;
/** One question for everything on a workflow's page. */
const WORKFLOW_PERMISSIONS = ["run", "publish", "archive"] as const;

function WorkflowDetail() {
  const params = useParams();
  const router = useRouter();
  const searchParams = useSearchParams();
  const tab = parseWorkflowTab(searchParams?.get(WORKFLOW_TAB_PARAM));
  const id = typeof params.id === "string" ? params.id : "";
  const [workflow, setWorkflow] = useState<Workflow | null>(null);
  const [versions, setVersions] = useState<WorkflowVersion[]>([]);
  const [selectedVersion, setSelectedVersion] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notFound, setNotFound] = useState(false);
  const control = useWorkflowLayout();
  // The graph's collapsed loops are URL state (`?collapsed=`), kept across a version switch and
  // carried to the run view.
  const { collapsed, setCollapsed } = useCollapsedLoops();

  // Bumped to reload the workflow and its versions (after a publish, a 409 or a 412).
  const [reloads, setReloads] = useState(0);
  const reload = useCallback(() => setReloads((n) => n + 1), []);

  useEffect(() => {
    if (!id) return;
    let cancelled = false;
    Promise.all([getWorkflow(id), listWorkflowVersions(id)])
      .then(([wf, vs]) => {
        if (cancelled) return;
        setWorkflow(wf);
        setVersions(vs);
        setSelectedVersion(vs[0]?.version ?? null);
      })
      .catch((reason: unknown) => {
        if (cancelled) return;
        if (reason instanceof ApiError && reason.status === 404) setNotFound(true);
        else setError(reason instanceof Error ? reason.message : "Failed to load the workflow");
      });
    return () => {
      cancelled = true;
    };
  }, [id, reloads]);

  const [tools, setTools] = useState<ToolDefinition[]>([]);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [otherWorkflows, setOtherWorkflows] = useState<{ id: string; name: string }[]>([]);
  const permissions = usePermissions("workflow", workflow?.id, WORKFLOW_PERMISSIONS);
  const [selectedStepId, setSelectedStepId] = useState<string | null>(null);
  const clearStep = useCallback(() => setSelectedStepId(null), []);
  // Tool declarations and agent names say what a step does; each is best effort (a step still shows its ids without them).
  useEffect(() => {
    let cancelled = false;
    listTools().then((t) => { if (!cancelled) setTools(t); }).catch(() => undefined);
    api.agents.list().then((a) => { if (!cancelled) setAgents(a); }).catch(() => undefined);
    Promise.resolve().then(() => listWorkflows()).then((w) => { if (!cancelled && Array.isArray(w)) setOtherWorkflows(w); }).catch(() => undefined);
    return () => { cancelled = true; };
  }, []);
  // Step summaries name agents and sub-workflows by id.
  const agentNames = useMemo(() => Object.fromEntries([...agents, ...otherWorkflows].map((a) => [a.id, a.name])), [agents, otherWorkflows]);

  const current = versions.find((v) => v.version === selectedVersion) ?? null;
  const spec = current?.spec ?? null;
  const graphSpec = spec ?? workflow?.draft_spec ?? null;
  // The cached AI explanation of the shown published version (a draft has none); loading it never generates.
  const explanation = useWorkflowExplanation(id, current?.version ?? null);

  const selectedStep = findStepById(graphSpec, selectedStepId);
  const stepAgent: StepAgentInfo | null = (() => {
    if (selectedStep?.type !== "agent") return null;
    const found = agents.find((a) => a.id === selectedStep.agent_id);
    const model = found?.latest_spec_summary?.model;
    return {
      id: selectedStep.agent_id,
      name: found?.name ?? selectedStep.agent_id,
      version: selectedStep.version ?? found?.latest_version ?? null,
      pinned: Boolean(selectedStep.version),
      model: model?.name ? [model.provider, model.name].filter(Boolean).join("/") : null,
    };
  })();
  const stepTool = selectedStep?.type === "tool" ? tools.find((t) => t.id === selectedStep.tool_id) ?? null : null;
  const stepNext = selectedStep && selectedStep.type !== "branch" && graphSpec
    ? buildWorkflowGraph(graphSpec).edges.filter((e) => e.source === selectedStep.id).map((e) => e.target)
    : [];
  // Selecting the open step again keeps it open; the panel's close button and Esc close it.
  const selectStep = (stepId: string) => setSelectedStepId(stepId);

  const versionSelect = workflow ? (
    <div className="flex items-center gap-2">
      <label htmlFor="workflow-version" className="text-label text-muted-foreground">Version</label>
      <Select
        id="workflow-version"
        data-testid="workflow-version-select"
        value={String(selectedVersion ?? "")}
        disabled={versions.length === 0}
        onValueChange={(v) => { setSelectedVersion(Number(v)); setSelectedStepId(null); }}
        className={selectClass}
      >
        {versions.length === 0 ? <option value="">No published version</option> : null}
        {versions.map((v) => (
          <option key={v.version} value={v.version}>v{v.version}{v.version === workflow.latest_version ? " (latest)" : ""}</option>
        ))}
      </Select>
    </div>
  ) : null;

  return (
    <TraceSheetHost tabParam={WORKFLOW_TRACE_TAB_PARAM}>
      <div className="flex h-full min-h-[32rem] min-w-0 flex-col">
        <WorkflowHeader workflowId={id} name={workflow?.name ?? null} tab={tab} actions={
          <>
            {versionSelect}
            {workflow && !workflow.archived ? <EditInArchitectLink workflowId={workflow.id} revision={workflow.revision} /> : null}
            {workflow && permissions.can("archive") ? <WorkflowArchiveMenu workflow={workflow} onChanged={setWorkflow} /> : null}
          </>
        } />
        {workflow ? <WorkflowDraftBar workflow={workflow} live={latestVersionOf(workflow, versions)} onChanged={reload} canPublish={permissions.can("publish")} /> : null}
        {workflow ? <WorkflowOpenItems spec={workflow.draft_spec} /> : null}
        {workflow && !workflow.archived ? <ImportResolutionPanel key={workflow.id} workflowId={workflow.id} revision={workflow.revision} onChanged={reload} /> : null}
        {workflow?.archived ? <WorkflowArchivedBanner workflow={workflow} onChanged={setWorkflow} mayUnarchive={permissions.can("archive")} /> : null}
        {workflow ? <PermissionNotice kind="workflow" id={workflow.id} actions={WORKFLOW_ACTIONS} className="flex min-w-0 flex-col gap-2 px-4 pt-2 empty:hidden" /> : null}
        {notFound || error || !workflow ? (
          <div className="p-4">
            {notFound ? <p role="alert" data-testid="workflow-not-found" className="rounded-md border border-destructive/30 bg-destructive/10 p-3 text-body text-destructive-text">Workflow not found.</p> : null}
            {error ? <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/10 p-3 text-body text-destructive-text">{error}</p> : null}
            {!workflow && !notFound && !error ? <p className="text-muted-foreground">Loading workflow…</p> : null}
          </div>
        ) : null}

        {workflow && tab === "graph" ? (
          <div className="relative min-h-0 min-w-0 flex-1">
            <WorkflowFloatingPanel control={control} title="Workflow">
              <div className="min-w-0 space-y-2 border-b border-border p-4 empty:hidden">
                {graphSpec?.description ? <p className="text-label text-muted-foreground">{graphSpec.description}</p> : null}
                {current ? (
                  <p className="text-caption text-muted-foreground">Published {formatDateTime(current.created_at)} by <span className="font-mono">{subjectLabel(current.created_by)}</span></p>
                ) : (
                  <p role="status" data-testid="workflow-unpublished-note" className="rounded-md border border-border bg-muted/40 p-2 text-label text-foreground">
                    No published version: showing the draft.
                    {/* The same conditions as the draft bar's Publish button: never name a button that is not there. */}
                    {workflow.draft_spec && !workflow.archived && permissions.can("publish") ? ` To run it, use Publish v${(workflow.latest_version ?? 0) + 1} at the top of the page.` : null}
                  </p>
                )}
              </div>
              {permissions.can("run") ? (
                <WorkflowRunPanel
                  workflowId={workflow.id}
                  workflowName={workflow.name}
                  version={current?.version ?? null}
                  spec={spec}
                  onStarted={(runId) => router.push(routes.workflowRun(workflow.id, runId, { collapsed }))}
                />
              ) : null}
              <WorkflowRunHistory
                workflowId={workflow.id}
                limit={RECENT_RUNS}
                title="Recent runs"
                variant="panel"
                footer={
                  <Link href={routes.workflow(workflow.id, { tab: "runs" })} data-testid="workflow-all-runs" className="rounded-sm text-label text-info-text underline-offset-4 outline-none hover:underline focus-visible:ring-2 focus-visible:ring-ring">
                    All runs
                  </Link>
                }
              />
              {graphSpec ? (
                <PanelCard title="Steps" titleId="workflow-steps-heading">
                  <WorkflowStepList key={`${id}:${selectedVersion ?? "draft"}`} spec={graphSpec} collapsedLoops={collapsed} onCollapsedLoopsChange={setCollapsed} selectedStepId={selectedStepId} onSelectStep={selectStep} agentNames={agentNames} />
                </PanelCard>
              ) : null}
              <AccessSection
                kind="workflow"
                id={workflow.id}
                heading={false}
                wrapper={(content) => (
                  <PanelCard title="Access" titleId="workflow-access-heading">
                    {content}
                  </PanelCard>
                )}
              />
              <SecretsUsed
                key={`${workflow.id}:${workflow.revision}:${workflow.latest_version}`}
                kind="workflow"
                id={workflow.id}
                wrapper={(content) => (
                  <PanelCard title="Secrets used" titleId="workflow-secrets-heading">
                    {content}
                  </PanelCard>
                )}
              />
            </WorkflowFloatingPanel>
            {graphSpec && selectedStep ? (
              <aside
                aria-labelledby="workflow-step-details-heading"
                data-testid="workflow-step-details"
                data-placement={control.layout.panel === "sheet" ? "bottom" : "right"}
                className={cn(
                  "absolute z-20 flex min-w-0 flex-col rounded-lg border border-border bg-surface-raised shadow-overlay",
                  control.layout.panel === "sheet"
                    ? "inset-x-3 bottom-3 max-h-[60%]"
                    : "bottom-4 right-4 top-4 w-[calc(100%-2rem)] md:w-[24rem]",
                )}
              >
                <div className="min-h-0 flex-1 overflow-y-auto p-4">
                  <h2 id="workflow-step-details-heading" className="mb-3 text-label font-semibold text-foreground">Step details</h2>
                  <StepDefinitionPanel
                    step={selectedStep}
                    tool={stepTool}
                    agent={stepAgent}
                    next={stepNext}
                    explanation={<StepExplanation control={explanation} stepId={selectedStep.id} published={current !== null} />}
                    onClose={clearStep}
                  />
                </div>
              </aside>
            ) : null}
            {graphSpec ? (
              <WorkflowCanvas key={`${id}:${selectedVersion ?? "draft"}`} spec={graphSpec} className="absolute inset-0" collapsedLoops={collapsed} onCollapsedLoopsChange={setCollapsed} selectedStepId={selectedStepId} onSelectStep={selectStep} agentNames={agentNames} />
            ) : (
              <div className="absolute inset-0 flex items-center justify-center bg-background">
                <p className="text-label text-muted-foreground">No definition to show.</p>
              </div>
            )}
          </div>
        ) : null}

        {workflow && tab === "access" ? (
          <div className="mx-auto flex w-full min-w-0 max-w-3xl flex-col gap-6 px-4 py-6">
            <ResourceAccessPanel kind="workflow" id={workflow.id} />
            <AccessSection
              kind="workflow"
              id={workflow.id}
              heading={false}
              wrapper={(content) => (
                <div className="min-w-0">
                  <h2 id={`access-${workflow.id}-title`} className="mb-1.5 text-label font-semibold text-foreground">
                    What this workflow may use
                  </h2>
                  {content}
                </div>
              )}
            />
            <SecretsUsed kind="workflow" id={workflow.id} />
          </div>
        ) : null}

        {workflow && tab === "runs" ? (
          <div className="min-w-0 p-4">
            <WorkflowRunHistory workflowId={workflow.id} onRerunStarted={(newRunId) => router.push(routes.workflowRun(workflow.id, newRunId))} />
          </div>
        ) : null}
      </div>
    </TraceSheetHost>
  );
}

export default function WorkflowDetailPage() {
  // useSearchParams (the tab, the trace Sheet) needs a Suspense boundary for the static prerender.
  return (
    <Suspense fallback={<p className="p-4 text-muted-foreground">Loading workflow…</p>}>
      <WorkflowDetail />
    </Suspense>
  );
}
