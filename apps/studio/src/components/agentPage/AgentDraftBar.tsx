"use client";

/**
 * The agent page header's draft status, on every tab: a notice when nothing is published yet or the
 * draft differs from the latest published version, "Review changes" and "Publish vN+1" behind a
 * confirmation dialog. On the Editor tab the button runs the editor's own publish, so its notices and
 * inline errors stay with the fields; elsewhere the outcome is shown here.
 */
import React, { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { getPublishGrants, type PublishGrants } from "@/lib/agentGrants";
import { api, ApiError, type Agent, type AgentVersion } from "@/lib/api";
import { routes } from "@/lib/routes";
import { compareParam } from "@/lib/routes/agents";
import { usePermissions } from "@/lib/permissions";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { Button } from "@/components/ui/Button";
import { toast } from "@/components/ui/Toaster";
import { PublishWarnings } from "@/components/agents/PublishWarnings";
import { publishWarningsOf, type PublishWarning } from "@/components/agents/agentCapabilities";
import { readableError } from "@/components/agents/readableError";
import { AGENT_PERMISSIONS } from "./agentPermissions";
import { draftDiffersFromLatest } from "./agentDraft";
import type { EditorPublish } from "./AgentPageContext";

export const AGENT_NOT_PUBLISHED_TEXT = "Not published yet: this agent has a draft only. Publish it to run it.";
export const AGENT_UNSAVED_TEXT = "This agent has unsaved edits. Save the draft to publish them.";

export function agentUnpublishedText(version: number): string {
  return `This agent has unpublished changes (draft differs from v${version})`;
}

export interface AgentDraftBarProps {
  agent: Agent;
  /** Null while loading. */
  versions: AgentVersion[] | null;
  /** The mounted Editor tab's publish; null on every other tab. */
  editor: EditorPublish | null;
  /** Re-read the agent after a publish or a 409. */
  onPublished: () => Promise<void>;
}

export function AgentDraftBar({ agent, versions, editor, onPublished }: AgentDraftBarProps) {
  const mayPublish = usePermissions("agent", agent.id, AGENT_PERMISSIONS).can("publish");
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [published, setPublished] = useState<{ version: number; warnings: PublishWarning[] } | null>(null);
  const publishRef = useRef<HTMLButtonElement>(null);
  // What publishing would newly grant (an MCP server, secret or memory store); read when the dialog opens.
  const [grants, setGrants] = useState<PublishGrants | null>(null);
  useEffect(() => {
    if (!confirming) return;
    const controller = new AbortController();
    setGrants(null);
    Promise.resolve()
      .then(() => getPublishGrants("agent", agent.id, controller.signal))
      .then((found) => {
        if (!controller.signal.aborted) setGrants(found?.message || found?.warnings?.length ? found : null);
      })
      .catch(() => undefined); // best effort: the server refuses a publish that may not grant
    return () => controller.abort();
  }, [confirming, agent.id]);

  const live = agent.latest_version;
  const differs = live === null || (agent.draft_dirty ?? (versions ? draftDiffersFromLatest(agent, versions) : false));
  const unsaved = editor?.dirty ?? false;
  const nextVersion = (live ?? 0) + 1;

  const open = () => { setError(null); setNotice(null); setPublished(null); setConfirming(true); };

  const publish = async () => {
    if (editor) {
      setConfirming(false);
      editor.publish();
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const version = await api.versions.create(agent.id);
      setConfirming(false);
      setPublished({ version: version.version, warnings: publishWarningsOf(version) });
      toast.success(`Published ${agent.name} v${version.version}`);
      await onPublished();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setConfirming(false);
        setNotice(readableError(err.message));
        await onPublished();
      } else {
        setError(err instanceof ApiError && err.message ? `Could not publish: ${readableError(err.message)}` : "Could not publish the agent. Try again.");
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      {published && !editor ? (
        <div role="status" data-testid="agent-published-notice" className="space-y-2 border-b border-border bg-muted px-4 py-2 text-label text-foreground md:px-6">
          <p>Published v{published.version}.</p>
          <PublishWarnings warnings={published.warnings} />
        </div>
      ) : null}
      {notice ? (
        <p role="alert" data-testid="agent-publish-notice" className="border-b border-border bg-warning/10 px-4 py-2 text-label text-warning-text md:px-6">{notice}</p>
      ) : null}
      {!agent.archived && (differs || unsaved) ? (
        <div
          role="status"
          data-testid="agent-draft-notice"
          className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-2 border-b border-border bg-warning/10 px-4 py-2 text-label text-warning-text md:px-6"
        >
          <span className="min-w-0 flex-1">{unsaved ? AGENT_UNSAVED_TEXT : live === null ? AGENT_NOT_PUBLISHED_TEXT : agentUnpublishedText(live)}</span>
          {live !== null && differs && !unsaved ? (
            <Button size="sm" variant="secondary" asChild>
              <Link href={routes.agentEditor(agent.id, { compare: compareParam(live, "draft") })}>Review changes</Link>
            </Button>
          ) : null}
          {mayPublish ? (
            <Button ref={publishRef} size="sm" data-testid="agent-publish" disabled={unsaved || busy || (editor?.busy ?? false)} onClick={open}>
              Publish v{nextVersion}
            </Button>
          ) : null}
        </div>
      ) : null}
      {confirming ? (
        <ConfirmDialog
          title={`Publish v${nextVersion} of ${agent.name}?`}
          description={
            <div className="space-y-2">
              <p>{live === null ? "The draft becomes the first published version." : `Live v${live} will be replaced for new runs by the draft.`}</p>
              <p>A published version never changes. Any publish warnings are shown after it is published.</p>
              <PublishWarnings title="Warnings" warnings={publishWarningsOf(grants)} />
              {grants?.message ? (
                <div data-testid="agent-publish-grants" className="rounded-md border border-border bg-fill-hover p-2 text-foreground">
                  <p>{grants.message}</p>
                  {grants.can_approve ? null : <p role="status" className="mt-1 text-caption text-muted-foreground">An admin must publish this version.</p>}
                </div>
              ) : null}
            </div>
          }
          confirmLabel={`Publish v${nextVersion}`}
          busy={busy}
          confirmDisabled={grants !== null && !grants.can_approve}
          error={error}
          onConfirm={() => void publish()}
          onCancel={() => setConfirming(false)}
          fallbackFocus={() => publishRef.current}
        />
      ) : null}
    </>
  );
}
