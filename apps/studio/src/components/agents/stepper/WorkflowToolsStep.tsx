"use client";

import React from "react";
import Link from "next/link";
import type { Workflow } from "@/lib/workflows";
import { routes } from "@/lib/routes";
import { Button } from "@/components/ui/Button";
import { Select } from "@/components/ui/Select";
import {
  DEFAULT_WORKFLOW_MAX_CALLS,
  DEFAULT_WORKFLOW_TIMEOUT_SECONDS,
  defaultWorkflowToolName,
  MAX_WORKFLOW_CALLS_LIMIT,
  MAX_WORKFLOW_DESCRIPTION_CHARS,
  MAX_WORKFLOW_TIMEOUT_SECONDS,
  MAX_WORKFLOW_TOOLS_PER_AGENT,
  workflowToolProblems,
  workflowToolsOf,
  workflowToolsValue,
  type WorkflowToolRefSpec,
} from "../workflowTools";
import type { AgentSpec } from "@/lib/api";
import { fieldClass, labelClass } from "./fieldStyles";
import { FieldProblem, groupClass, hintClass, legendClass, NumberField, problemClass } from "./knowledgeMemoryFields";
import { firstSentence, workflowTraits, type PickerItem } from "../toolsPicker/model";
import { RiskBadges, SectionCard, ToolRow } from "../toolsPicker/parts";
import type { LoadedList } from "../toolsPicker/useListWhen";

/** Element id of a ref's field (`workflow-tool-<index>-<field>`), matching `workflowToolProblems` fields. */
export const workflowToolFieldId = (field: string) => `workflow-tool-${field}`;
const fieldId = workflowToolFieldId;

export interface WorkflowItem extends PickerItem {
  title: string;
  workflow: Workflow | null;
}

/** The published workflows offered, then those the spec lists that are not among them, so every ref has a row. */
export function workflowItems(workflows: readonly Workflow[] | null, refs: readonly WorkflowToolRefSpec[]): WorkflowItem[] {
  const chosen = new Set(refs.map((ref) => ref.workflow_id));
  const offered = (workflows ?? []).filter((workflow) => workflow.latest_version != null && !workflow.archived);
  const full = refs.length >= MAX_WORKFLOW_TOOLS_PER_AGENT;
  const row = (id: string, workflow: Workflow | null): WorkflowItem => {
    const title = workflow?.name ?? (workflows === null ? id : "Unknown workflow");
    const described = refs.find((ref) => ref.workflow_id === id)?.description;
    const summary = firstSentence(described || workflow?.draft_spec?.description) || (workflow?.latest_version != null ? `Version ${workflow.latest_version}` : "");
    return { key: id, title, name: title, summary, checked: chosen.has(id), disabled: !chosen.has(id) && full, workflow };
  };
  const listed = new Set(offered.map((workflow) => workflow.id));
  return [
    ...offered.map((workflow) => row(workflow.id, workflow)),
    ...[...chosen].filter((id) => !listed.has(id)).map((id) => row(id, (workflows ?? []).find((workflow) => workflow.id === id) ?? null)),
  ];
}

/**
 * The Tools step's "Workflows as tools" section (`spec.workflow_tools`): published workflows of this tenant the model
 * may call like tools. The workflow's input is the tool's parameters; each call is a child run. Per workflow: tool
 * name, description, version, wait or background, timeout and the most calls per run, in the selected workflow's row.
 */
export function WorkflowToolsSection({
  spec,
  onSpecChange,
  list,
  items,
  shown,
  searching,
}: {
  spec: AgentSpec;
  onSpecChange: (patch: Record<string, unknown>) => void;
  list: LoadedList<Workflow>;
  items: WorkflowItem[];
  shown: WorkflowItem[];
  searching: boolean;
}) {
  const refs = workflowToolsOf(spec);
  const workflows = list.items;
  const problems = workflowToolProblems(spec);
  const problemFor = (field: string) => problems.find((p) => p.field === field)?.message ?? null;
  const write = (next: WorkflowToolRefSpec[]) => onSpecChange({ workflow_tools: workflowToolsValue(next) });
  const update = (index: number, patch: Partial<WorkflowToolRefSpec>) => write(refs.map((ref, i) => (i === index ? { ...ref, ...patch } : ref)));
  const select = (ids: string[], on: boolean) => {
    const changed = new Set(ids);
    if (!on) return write(refs.filter((ref) => !changed.has(ref.workflow_id)));
    const chosen = new Set(refs.map((ref) => ref.workflow_id));
    write([...refs, ...ids.filter((id) => !chosen.has(id)).map((id) => ({ workflow_id: id }))]);
  };
  const visible = new Set(shown.map((item) => item.key));

  const settings = (ref: WorkflowToolRefSpec, index: number) => {
    const workflow = (workflows ?? []).find((w) => w.id === ref.workflow_id);
    const unknown = workflows !== null && !workflow;
    const titleId = `workflow-tool-${index}-title`;
    const name = workflow?.name ?? (workflows === null ? ref.workflow_id : "Unknown workflow");
    const derived = defaultWorkflowToolName(workflow?.name, ref.workflow_id);
    const pinned = ref.version !== undefined && ref.version !== "latest";
    const background = ref.mode === "background";
    return (
      <section aria-labelledby={titleId} data-testid="workflow-tool-ref" className={groupClass}>
        <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
          <div className="min-w-0">
            <h4 id={titleId} className={`${legendClass} break-words px-0`}>
              {name}
            </h4>
            <p className="break-all font-mono text-caption text-muted-foreground">{ref.workflow_id}</p>
            {workflow ? (
              <Link href={routes.workflow(workflow.id)} className="text-caption text-foreground underline underline-offset-2">
                Open workflow
              </Link>
            ) : null}
          </div>
          <Button id={fieldId(`${index}-workflow_id`)} size="sm" variant="ghost" onClick={() => write(refs.filter((_, i) => i !== index))} aria-label={`Remove ${name}`}>
            Remove
          </Button>
        </div>
        {unknown ? <p className={problemClass}>This workflow does not exist, or is archived or hidden from you. Publishing will fail until it is removed.</p> : null}
        {workflow && workflow.latest_version == null ? <p className={problemClass}>This workflow has no published version. Publishing will fail until it is published.</p> : null}
        {problemFor(`${index}-workflow_id`) ? <p className={problemClass}>{problemFor(`${index}-workflow_id`)}</p> : null}

        <div className="grid min-w-0 grid-cols-1 gap-4 sm:grid-cols-2">
          <div className="min-w-0">
            <label htmlFor={fieldId(`${index}-name`)} className={labelClass}>
              Tool name
            </label>
            <input
              id={fieldId(`${index}-name`)}
              type="text"
              className={fieldClass}
              value={ref.name ?? ""}
              placeholder={derived}
              spellCheck={false}
              autoComplete="off"
              aria-invalid={problemFor(`${index}-name`) ? true : undefined}
              aria-describedby={`${fieldId(`${index}-name`)}-hint ${fieldId(`${index}-name`)}-problem`}
              onChange={(event) => update(index, { name: event.target.value === "" ? undefined : event.target.value })}
            />
            <p id={`${fieldId(`${index}-name`)}-hint`} className={hintClass}>
              What the model calls it. Empty: <code className="font-mono">{derived}</code>, from the workflow&apos;s name.
            </p>
            <FieldProblem id={`${fieldId(`${index}-name`)}-problem`} message={problemFor(`${index}-name`)} />
          </div>
          <div className="min-w-0">
            <label htmlFor={fieldId(`${index}-version-mode`)} className={labelClass}>
              Version
            </label>
            <Select
              id={fieldId(`${index}-version-mode`)}
              value={pinned ? "pinned" : "latest"}
              onValueChange={(mode) => update(index, { version: mode === "pinned" ? (workflow?.latest_version ?? 1) : undefined })}
              className="w-full"
            >
              <option value="latest">Latest published</option>
              <option value="pinned">Pinned version</option>
            </Select>
            <p className={hintClass}>Latest is resolved when the tool is called.</p>
          </div>
        </div>
        {pinned ? (
          <NumberField
            id={fieldId(`${index}-version`)}
            label="Pinned version"
            value={ref.version}
            min={1}
            max={workflow?.latest_version ?? 1_000_000}
            onChange={(value) => update(index, { version: value === undefined ? 1 : (value as number | string) })}
            problem={problemFor(`${index}-version`)}
          />
        ) : null}

        <div className="min-w-0">
          <label htmlFor={fieldId(`${index}-mode`)} className={labelClass}>
            When called
          </label>
          <Select
            id={fieldId(`${index}-mode`)}
            value={background ? "background" : "wait"}
            onValueChange={(mode) => update(index, { mode: mode === "background" ? "background" : undefined })}
            className="w-full"
          >
            <option value="wait">Wait for the result</option>
            <option value="background">Return a run reference at once</option>
          </Select>
          <p className={hintClass}>
            {background
              ? "The workflow keeps running on its own; the model only gets its run id. Use this for long workflows."
              : "The agent waits for the output, including approvals and inputs inside the workflow."}
          </p>
        </div>

        <div className="min-w-0">
          <label htmlFor={fieldId(`${index}-description`)} className={labelClass}>
            Description (optional)
          </label>
          <textarea
            id={fieldId(`${index}-description`)}
            rows={2}
            maxLength={MAX_WORKFLOW_DESCRIPTION_CHARS + 200}
            className={fieldClass}
            value={ref.description ?? ""}
            placeholder="What the model should use this workflow for"
            aria-invalid={problemFor(`${index}-description`) ? true : undefined}
            onChange={(event) => update(index, { description: event.target.value === "" ? undefined : event.target.value })}
          />
          <p className={hintClass}>Empty: the model is told the workflow&apos;s name and description.</p>
          <FieldProblem id={`${fieldId(`${index}-description`)}-problem`} message={problemFor(`${index}-description`)} />
        </div>

        <div className="grid min-w-0 grid-cols-1 gap-4 sm:grid-cols-2">
          {background ? null : (
            <NumberField
              id={fieldId(`${index}-timeout_seconds`)}
              label={`Timeout in seconds (1–${MAX_WORKFLOW_TIMEOUT_SECONDS})`}
              value={ref.timeout_seconds}
              min={1}
              max={MAX_WORKFLOW_TIMEOUT_SECONDS}
              placeholder={`${DEFAULT_WORKFLOW_TIMEOUT_SECONDS} (default)`}
              hint="The workflow is cancelled after this long, approvals included; the model reads an error."
              onChange={(value) => update(index, { timeout_seconds: value as number | string | undefined })}
              problem={problemFor(`${index}-timeout_seconds`)}
            />
          )}
          <NumberField
            id={fieldId(`${index}-max_calls_per_run`)}
            label={`Max calls per run (1–${MAX_WORKFLOW_CALLS_LIMIT})`}
            value={ref.max_calls_per_run}
            min={1}
            max={MAX_WORKFLOW_CALLS_LIMIT}
            placeholder={`${DEFAULT_WORKFLOW_MAX_CALLS} (default)`}
            hint="More calls in one run are refused."
            onChange={(value) => update(index, { max_calls_per_run: value as number | string | undefined })}
            problem={problemFor(`${index}-max_calls_per_run`)}
          />
        </div>
      </section>
    );
  };

  return (
    <SectionCard
      id="workflow-tools"
      title="Workflows as tools"
      noun="workflows"
      testId="workflow-tools-section"
      items={items}
      shown={shown}
      searching={searching}
      forceOpen={list.error !== null || problems.length > 0}
      room={MAX_WORKFLOW_TOOLS_PER_AGENT - refs.length}
      selectAllId={fieldId("list")}
      onSelect={select}
    >
      <p className="text-caption text-muted-foreground">
        The model can call a published workflow like a tool: the workflow&apos;s input is the tool&apos;s parameters and each call is its own run, with the
        workflow&apos;s steps, approvals and access. Publishing this agent needs permission to run each workflow.
      </p>
      {list.error ? (
        <p role="alert" className={problemClass}>
          Could not load workflows: {list.error}
        </p>
      ) : workflows === null ? (
        <p role="status" className="text-caption text-muted-foreground">
          Loading workflows…
        </p>
      ) : items.length === 0 ? (
        <p data-testid="workflow-tools-empty" className="text-label text-muted-foreground">
          No published workflows yet.{" "}
          <Link href={routes.workflows()} className="text-foreground underline underline-offset-2">
            Publish a workflow first
          </Link>
          .
        </p>
      ) : null}
      <ul className="min-w-0">
        {items.map((item) => {
          // From the workflow's current definition (the list carries the draft).
          const traits = workflowTraits(item.workflow?.draft_spec);
          return (
            <ToolRow
              key={item.key}
              item={item}
              label={`Use workflow ${item.title} as a tool`}
              title={item.title}
              hidden={!visible.has(item.key)}
              onToggle={() => select([item.key], !item.checked)}
              badges={<RiskBadges waits={traits.waits} long={traits.long} />}
            >
              {refs.map((ref, index) => (ref.workflow_id === item.key ? <div key={index} className="min-w-0 pb-3 pl-6">{settings(ref, index)}</div> : null))}
            </ToolRow>
          );
        })}
      </ul>
      <p className={hintClass} aria-live="polite" data-testid="workflow-tools-count">
        {refs.length} added (max {MAX_WORKFLOW_TOOLS_PER_AGENT})
      </p>
      {problemFor("list") ? <p className={problemClass}>{problemFor("list")}</p> : null}
    </SectionCard>
  );
}
