"use client";

import React, { useCallback, useEffect, useState } from "react";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { DataList, type DataListColumn } from "@/components/shared/DataList";
import { Button } from "@/components/ui/Button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/Dialog";
import { api, type Agent } from "@/lib/api";
import { listConversations, type Conversation } from "@/lib/conversations";
import { useCan } from "@/lib/permissions";
import {
  createRunSubscription,
  deleteRunSubscription,
  listRunSubscriptions,
  SUBSCRIPTION_STATUSES,
  type RunSubscription,
  type SubscriptionStatus,
} from "@/lib/runSubscriptions";
import { listSchedules, type WorkflowSchedule } from "@/lib/schedules";

const inputClass = "w-full rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";
const errorClass = "rounded-md border border-destructive/30 bg-destructive/10 p-2 text-label text-destructive-text";

const message = (reason: unknown, fallback: string) => (reason instanceof Error ? reason.message : fallback);
const conversationName = (conversations: Conversation[], id: string) => conversations.find((c) => c.id === id)?.title || id;

/** Delete needs `run` on the agent the subscription wakes. */
function DeleteButton({ row, name, onDelete }: { row: RunSubscription; name: string; onDelete: () => void }) {
  if (!useCan("agent", row.agent_id, "run")) return null;
  return <Button size="sm" variant="ghost" aria-label={`Delete subscription of ${name}`} onClick={onDelete}>Delete</Button>;
}

/** New subscription: which agent conversation to wake, for which runs of the workflow, on which statuses. */
function NewSubscriptionDialog({ workflowId, agents, schedules, onClose, onCreated }: {
  workflowId: string;
  agents: Agent[];
  schedules: WorkflowSchedule[];
  onClose: () => void;
  onCreated: (created: RunSubscription, conversations: Conversation[]) => void;
}) {
  const [agentId, setAgentId] = useState("");
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [conversationId, setConversationId] = useState("");
  const [scheduleId, setScheduleId] = useState("");
  const [on, setOn] = useState<SubscriptionStatus[]>(["completed", "failed"]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setConversations([]);
    setConversationId("");
    if (!agentId) return;
    let cancelled = false;
    listConversations({ agentId, limit: 50 })
      .then((page) => {
        if (!cancelled) setConversations(page.items);
      })
      .catch((reason: unknown) => {
        if (!cancelled) setError(message(reason, "Failed to load the conversations"));
      });
    return () => {
      cancelled = true;
    };
  }, [agentId]);

  const toggle = (status: SubscriptionStatus) =>
    setOn((current) => SUBSCRIPTION_STATUSES.filter((s) => (s === status ? !current.includes(s) : current.includes(s))));

  const save = async (event: React.FormEvent) => {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      const created = await createRunSubscription({
        conversation_id: conversationId,
        source: scheduleId ? { schedule_id: scheduleId } : { workflow_id: workflowId },
        on,
      });
      onCreated(created, conversations);
    } catch (reason) {
      setError(message(reason, "Failed to create the subscription"));
      setBusy(false);
    }
  };

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>New subscription</DialogTitle>
          <DialogDescription>Each matching run that finishes starts one turn of the agent in the conversation.</DialogDescription>
        </DialogHeader>
        <form onSubmit={save} className="flex flex-col gap-3">
          <label className="space-y-1 text-label font-medium text-foreground">
            <span>Agent</span>
            <select value={agentId} onChange={(e) => setAgentId(e.target.value)} required className={inputClass}>
              <option value="">Choose an agent</option>
              {agents.map((agent) => <option key={agent.id} value={agent.id}>{agent.name}</option>)}
            </select>
          </label>
          <label className="space-y-1 text-label font-medium text-foreground">
            <span>Conversation</span>
            <select value={conversationId} onChange={(e) => setConversationId(e.target.value)} required disabled={!agentId} className={inputClass}>
              <option value="">Choose a conversation</option>
              {conversations.map((c) => <option key={c.id} value={c.id}>{c.title || c.id}</option>)}
            </select>
          </label>
          <label className="space-y-1 text-label font-medium text-foreground">
            <span>Runs</span>
            <select value={scheduleId} onChange={(e) => setScheduleId(e.target.value)} className={inputClass}>
              <option value="">All runs of this workflow</option>
              {schedules.map((s) => <option key={s.id} value={s.id}>{`Schedule ${s.name}`}</option>)}
            </select>
          </label>
          <fieldset className="flex flex-wrap gap-3 text-label text-foreground">
            <legend className="mb-1 font-medium">Wake the agent when a run is</legend>
            {SUBSCRIPTION_STATUSES.map((status) => (
              <label key={status} className="flex items-center gap-1">
                <input type="checkbox" checked={on.includes(status)} onChange={() => toggle(status)} />
                {status}
              </label>
            ))}
          </fieldset>
          {error ? <p role="alert" className={errorClass}>{error}</p> : null}
          <DialogFooter>
            <Button variant="secondary" onClick={onClose}>Cancel</Button>
            <Button type="submit" disabled={busy || !conversationId || on.length === 0}>{busy ? "Subscribing…" : "Subscribe"}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

/** The workflow's run subscriptions: which agent conversations its finished runs wake. */
export function RunSubscriptions({ workflowId }: { workflowId: string }) {
  const [rows, setRows] = useState<RunSubscription[] | null>(null);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [schedules, setSchedules] = useState<WorkflowSchedule[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [deleting, setDeleting] = useState<RunSubscription | null>(null);
  const [busy, setBusy] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const mayRunAgents = useCan("agent", null, "run");

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoadError(null);
    try {
      const items = await listRunSubscriptions(workflowId, signal);
      if (!signal?.aborted) setRows(items);
    } catch (reason) {
      if (!signal?.aborted) setLoadError(message(reason, "Failed to load the subscriptions"));
    }
  }, [workflowId]);

  useEffect(() => {
    const controller = new AbortController();
    setRows(null);
    void load(controller.signal);
    // Names only: a failure leaves the ids showing.
    api.agents.list().then(setAgents).catch(() => undefined);
    listConversations({ limit: 100 }).then((page) => setConversations(page.items)).catch(() => undefined);
    listSchedules({ workflowId }).then((page) => setSchedules(page.items)).catch(() => undefined);
    return () => controller.abort();
  }, [load, workflowId]);

  const confirmDelete = async () => {
    if (!deleting) return;
    setBusy(true);
    setDeleteError(null);
    try {
      await deleteRunSubscription(deleting.id);
      setRows((current) => (current ?? []).filter((r) => r.id !== deleting.id));
      setDeleting(null);
    } catch (reason) {
      setDeleteError(message(reason, "Failed to delete the subscription"));
    } finally {
      setBusy(false);
    }
  };

  const columns: DataListColumn<RunSubscription>[] = [
    { id: "agent", header: "Agent", cell: (row) => agents.find((a) => a.id === row.agent_id)?.name ?? row.agent_id },
    { id: "conversation", header: "Conversation", cell: (row) => conversationName(conversations, row.conversation_id) },
    {
      id: "runs", header: "Runs",
      cell: (row) => (row.source.schedule_id ? `Schedule ${schedules.find((s) => s.id === row.source.schedule_id)?.name ?? row.source.schedule_id}` : "All runs"),
    },
    { id: "on", header: "On", cell: (row) => row.on.join(", ") },
    {
      id: "state", header: "State",
      cell: (row) => (row.enabled ? "Enabled" : <span className={row.disabled_reason ? "text-destructive-text" : undefined}>{row.disabled_reason ? `Disabled: ${row.disabled_reason}` : "Disabled"}</span>),
    },
    {
      id: "actions", header: <span className="sr-only">Actions</span>, align: "end",
      cell: (row) => <DeleteButton row={row} name={conversationName(conversations, row.conversation_id)} onDelete={() => { setDeleteError(null); setDeleting(row); }} />,
    },
  ];

  return (
    <section aria-labelledby="run-subscriptions-title" className="flex min-w-0 flex-col gap-2">
      <h2 id="run-subscriptions-title" className="text-body font-medium text-foreground">Run subscriptions</h2>
      <p className="text-label text-muted-foreground">An agent conversation that is woken when a run of this workflow finishes.</p>
      <DataList<RunSubscription>
        label="Run subscriptions"
        rows={rows ?? []}
        columns={columns}
        getRowId={(row) => row.id}
        toolbar={mayRunAgents ? <Button onClick={() => setCreating(true)}>New subscription</Button> : undefined}
        loading={rows === null && !loadError}
        error={loadError}
        onRetry={() => void load()}
        empty={{ title: "No subscriptions", description: "No agent is woken when this workflow's runs finish." }}
        testId="run-subscriptions"
      />
      {creating ? (
        <NewSubscriptionDialog
          workflowId={workflowId}
          agents={agents}
          schedules={schedules}
          onClose={() => setCreating(false)}
          onCreated={(created, found) => {
            setConversations((current) => [...found.filter((c) => !current.some((x) => x.id === c.id)), ...current]);
            setRows((current) => [created, ...(current ?? [])]);
            setCreating(false);
          }}
        />
      ) : null}
      {deleting ? (
        <ConfirmDialog
          title="Delete this subscription?"
          description="Finished runs stop waking the conversation. Turns already started are kept."
          confirmLabel="Delete subscription"
          destructive
          busy={busy}
          error={deleteError}
          onConfirm={() => void confirmDelete()}
          onCancel={() => setDeleting(null)}
        />
      ) : null}
    </section>
  );
}
