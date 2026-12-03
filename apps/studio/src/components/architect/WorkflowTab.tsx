"use client";

import React from "react";
import type { ArchitectOptions, CreatedItem } from "@/lib/architect";
import { Skeleton } from "@/components/ui/Skeleton";
import { WorkflowForm, type WorkflowFormProps } from "./WorkflowForm";

export interface WorkflowTabProps {
  options: ArchitectOptions | null;
  /** GET /architect `agents`: the Architect-made agents a step may use. */
  agents: readonly CreatedItem[];
  /** The existing workflow the form edits; absent: a new one. */
  initial?: WorkflowFormProps["initial"];
  /** The workflow being opened is still loading. */
  loading?: boolean;
  /** Why the chosen workflow could not be opened; no form is shown then. */
  openError?: string | null;
  /** Call after a workflow was saved, so the created list refreshes and the page keeps what was saved. */
  onSaved: NonNullable<WorkflowFormProps["onSaved"]>;
  /** Read the open workflow again. */
  onReload?: () => void;
}

/** The Workflow tab: the workflow form of the Architect page. */
export function WorkflowTab({ options, agents, initial, loading, openError, onSaved, onReload }: WorkflowTabProps) {
  if (openError) return <div role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 p-3 text-label text-destructive-text">{openError}</div>;
  if (!options || loading) return <div className="space-y-3" aria-busy="true"><Skeleton className="h-8 w-64" /><Skeleton className="h-48 w-full" /></div>;
  return <WorkflowForm options={options} agents={agents} initial={initial} onSaved={onSaved} onReload={onReload} />;
}
