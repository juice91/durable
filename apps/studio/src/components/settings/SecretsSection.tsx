"use client";

import { useCan, usePermissions } from "@/lib/permissions";
import { CopyButton } from "@/components/ui/CopyButton";
import React, { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { PermissionNotice } from "@/components/access/PermissionNotice";
import { DataList, type DataListColumn } from "@/components/shared/DataList";
import { RowMenu } from "@/components/shared/RowMenu";
import { DropdownMenuItem } from "@/components/ui/DropdownMenu";
import { ResourceAccessPanel } from "@/components/access/ResourceAccessPanel";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { Plus } from "lucide-react";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/Dialog";
import { toast } from "@/components/ui/Toaster";
import { ApiError } from "@/lib/api";
import { routes } from "@/lib/routes";
import { deleteSecret, listSecrets, secretRef, setSecretTags, type SecretInfo } from "@/lib/secrets";
import { useAccessEnabled } from "@/lib/useIam";
import { SecretFilters } from "./SecretFilters";
import { referringNames, SecretSheet } from "./SecretSheet";
import { SecretTagsEditor } from "./SecretTagsEditor";
import { SecretUsageList } from "./SecretUsageList";

/** What "why can't I?" asks about on the secrets list. */
const SECRET_ACTIONS = ["create"] as const;

function errorText(reason: unknown, fallback: string): string {
  return reason instanceof Error && reason.message ? reason.message : fallback;
}

/** What the delete dialog says: what still refers to the secret, when that is known. */
function deleteDescription(secret: SecretInfo | undefined): string {
  const referring = referringNames(secret);
  const named = referring.length > 0 ? `Still referred to by ${referring.join(", ")}. ` : "";
  return `${named}Anything that refers to this secret stops working until it is added again. This cannot be undone. To change the value, use Replace value; deleting also removes the access given to agents and workflows.`;
}

/** A secret row's menu: Replace value and Edit tags for who may edit it, Access for who may change access (an admin), Delete for who may delete it. */
function SecretActions({ secret, accessEnabled, onReplace, onTags, onAccess, onDelete }: { secret: SecretInfo; accessEnabled: boolean; onReplace: () => void; onTags: () => void; onAccess: () => void; onDelete: () => void }) {
  const permissions = usePermissions("secret", secret.name, ["archive", "edit"]);
  const manages = useCan("tenant", null, "manage_settings");
  const editable = !permissions.loading && permissions.can("edit");
  const access = accessEnabled && manages;
  const mayDelete = permissions.can("archive");
  const used = (secret.used_by ?? []).length > 0;
  if (!editable && !access && !mayDelete) return null;
  return (
    <RowMenu name={secret.name}>
      {editable ? (
        <DropdownMenuItem aria-label={`Replace value of ${secret.name}`} onSelect={onReplace}>
          Replace value
        </DropdownMenuItem>
      ) : null}
      {editable ? (
        <DropdownMenuItem aria-label={`Edit tags of ${secret.name}`} onSelect={onTags}>
          Edit tags
        </DropdownMenuItem>
      ) : null}
      {access ? (
        <DropdownMenuItem aria-label={`Access to ${secret.name}`} onSelect={onAccess}>
          Access
        </DropdownMenuItem>
      ) : null}
      {mayDelete ? (
        <DropdownMenuItem destructive disabled={used} title={used ? "Change the servers using this secret first" : undefined} aria-label={`Delete ${secret.name}`} onSelect={onDelete}>
          {used ? "Delete (in use)" : "Delete"}
        </DropdownMenuItem>
      ) : null}
    </RowMenu>
  );
}

/** The names of what refers to a secret, as the row shows them. */
function usedByNames(secret: SecretInfo): string[] {
  return (secret.usages ?? secret.used_by ?? []).map((use) => use.name);
}

/** The search matches what the row shows: name, tags and the names of what uses it. Never a value. */
function matchesSecret(secret: SecretInfo, query: string): boolean {
  const q = query.toLowerCase();
  return [secret.name, ...(secret.tags ?? []), ...usedByNames(secret)].some((text) => text.toLowerCase().includes(q));
}

function UsedBy({ secret }: { secret: SecretInfo }) {
  if (secret.usages) return <SecretUsageList secret={secret} />;
  const users = secret.used_by ?? [];
  if (users.length === 0) return <span className="text-muted-foreground">—</span>;
  return (
    <span data-testid={`secret-used-by-${secret.name}`} className="block text-caption text-muted-foreground">
      Used by{" "}
      {users.map((user, index) => (
        <React.Fragment key={user.server_id}>
          {index > 0 ? ", " : null}
          <Link href={routes.mcpServer(user.server_id)} className="text-foreground underline underline-offset-4 hover:no-underline">
            {user.name}
          </Link>
        </React.Fragment>
      ))}
    </span>
  );
}

/**
 * Settings → Secrets: the tenant's secret names (values are write-only and never shown), Add
 * secret and Replace value in a Sheet with a masked value, and Delete after a confirm. Agents and MCP headers refer to a
 * secret as `secret:<name>`. Each row carries its tags and what refers to it; the list filters by tag and by unused.
 */
export function SecretsSection() {
  const [secrets, setSecrets] = useState<SecretInfo[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [tagFilter, setTagFilter] = useState<string[]>([]);
  const [unusedOnly, setUnusedOnly] = useState(false);
  const [query, setQuery] = useState("");
  const headingRef = useRef<HTMLHeadingElement>(null);
  const [tagging, setTagging] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const accessEnabled = useAccessEnabled();
  const mayCreate = useCan("secret", null, "create");
  const [accessOf, setAccessOf] = useState<string | null>(null);
  // The open Sheet: Add (`replacing: null`) or Replace value of one secret.
  const [sheet, setSheet] = useState<{ replacing: string | null } | null>(null);
  const loadSeq = useRef(0);

  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      const listed = await listSecrets({ usages: true });
      if (seq !== loadSeq.current) return;
      setSecrets(listed);
      setLoadError(null);
    } catch (reason: unknown) {
      if (seq === loadSeq.current) setLoadError(errorText(reason, "Could not load secrets"));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const saved = (secretName: string, restarted: string[]) => {
    setSheet(null);
    const restart = restarted.length > 0 ? ` Restarted ${restarted.length} ${restarted.length === 1 ? "server" : "servers"} to pick it up.` : "";
    setStatus(`Secret ${secretName} saved. Use it as ${secretRef(secretName)}.${restart}`);
    toast.success("Secret saved");
    void load();
  };

  const remove = async (secretName: string) => {
    if (deleteBusy) return;
    setDeleteBusy(true);
    setDeleteError(null);
    try {
      await deleteSecret(secretName);
      setDeleting(null);
      setStatus(`Secret ${secretName} deleted.`);
      toast.success("Secret deleted");
      void load();
    } catch (reason: unknown) {
      if (reason instanceof ApiError && reason.status === 404) {
        setDeleting(null);
        setStatus(`Secret ${secretName} no longer exists.`);
        void load();
      } else if (reason instanceof ApiError && reason.status === 409) {
        setDeleting(null);
        setStatus(`Secret ${secretName} was not deleted. ${reason.message}`);
        void load();
      } else {
        setDeleteError(errorText(reason, "The secret could not be deleted"));
      }
    } finally {
      setDeleteBusy(false);
    }
  };

  const saveTags = async (secretName: string, next: string[]) => {
    await setSecretTags(secretName, next);
    setTagging(null);
    setStatus(`Tags of ${secretName} saved.`);
    void load();
  };

  const allTags = [...new Set((secrets ?? []).flatMap((secret) => secret.tags ?? []))].sort();
  // A tag no secret carries any more filters nothing: its button is gone, so it must not hide rows.
  const activeTags = tagFilter.filter((tag) => allTags.includes(tag));
  const shown = (secrets ?? []).filter(
    (secret) => activeTags.every((tag) => (secret.tags ?? []).includes(tag)) && (!unusedOnly || secret.unused === true),
  );

  // Not before the list is loaded: Add checks the typed name against it.
  const addButton = mayCreate ? (
    <Button variant="primary" size="sm" disabled={secrets === null} onClick={() => setSheet({ replacing: null })}>
      <Plus strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />
      Add secret
    </Button>
  ) : null;

  const listed = (secrets ?? []).length > 0 && !loadError;
  const columns: DataListColumn<SecretInfo>[] = [
    {
      id: "name",
      header: "Name",
      sortable: true,
      sortValue: (secret) => secret.name,
      cell: (secret) => (
        <span className="block min-w-28 sm:min-w-40">
          <span className="flex min-w-0 items-center gap-1">
            <span className="select-text break-all font-mono text-label font-medium text-foreground">{secret.name}</span>
            <CopyButton text={secret.name} label="secret name" />
          </span>
          {(secret.tags ?? []).length > 0 ? (
            <span data-testid={`secret-tags-${secret.name}`} className="flex flex-wrap gap-1">
              {(secret.tags ?? []).map((tag) => (
                <Badge key={tag} variant="outline">
                  {tag}
                </Badge>
              ))}
            </span>
          ) : null}
        </span>
      ),
    },
    { id: "used", header: "Used by", sortable: true, sortValue: (secret) => usedByNames(secret).length, cell: (secret) => <UsedBy secret={secret} /> },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "end",
      cell: (secret) => (
        <SecretActions
          secret={secret}
          accessEnabled={accessEnabled}
          onReplace={() => setSheet({ replacing: secret.name })}
          onTags={() => setTagging(secret.name)}
          onAccess={() => setAccessOf(secret.name)}
          onDelete={() => {
            setDeleteError(null);
            setDeleting(secret.name);
          }}
        />
      ),
    },
  ];

  return (
    <section id="secrets" aria-labelledby="settings-secrets" data-testid="settings-secrets" className="flex min-w-0 scroll-mt-4 flex-col gap-3 rounded-lg border border-border p-4">
      <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
        <div className="flex min-w-0 flex-1 basis-48 flex-col gap-1">
          <h2 id="settings-secrets" ref={headingRef} tabIndex={-1} className="text-title font-semibold text-foreground outline-none">
            Secrets
          </h2>
          <p className="text-label text-muted-foreground">
            Credentials agents and MCP servers can use without ever seeing them. Values are stored encrypted and never shown again; refer to one as <code>secret:&lt;name&gt;</code>.
          </p>
        </div>
        {addButton}
      </div>
      {(secrets ?? []).some((secret) => secret.incomplete) ? (
        <p data-testid="secrets-incomplete" className="text-label text-muted-foreground">
          Some MCP server headers could not be checked, so no secret is marked unused.
        </p>
      ) : null}
      {listed ? <p className="text-caption text-muted-foreground">Unused: nothing stored refers to it. A name computed while a run executes cannot be seen.</p> : null}
      <DataList<SecretInfo>
        label="Secrets"
        testId="secrets-list"
        rows={shown}
        columns={columns}
        getRowId={(secret) => secret.name}
        getRowProps={(secret) => ({ "data-secret": secret.name })}
        renderRowDetail={(secret) =>
          tagging === secret.name ? <SecretTagsEditor name={secret.name} tags={secret.tags ?? []} onSave={(next) => saveTags(secret.name, next)} onCancel={() => setTagging(null)} /> : null
        }
        searchPlaceholder={listed ? "Search by name, tag or use" : undefined}
        searchLabel="Search secrets"
        filterRow={matchesSecret}
        onSearchChange={setQuery}
        toolbar={listed ? <SecretFilters tags={allTags} selected={activeTags} onSelected={setTagFilter} unusedOnly={unusedOnly} onUnusedOnly={setUnusedOnly} /> : undefined}
        filtered={activeTags.length > 0 || unusedOnly}
        noMatchText={query.trim() ? "No secret matches the search." : "No secret matches the filter."}
        loading={secrets === null && !loadError}
        error={loadError}
        errorTestId="secrets-error"
        onRetry={() => void load()}
        empty={{ title: "No secrets yet.", testId: "secrets-empty", action: addButton }}
      />
      <PermissionNotice kind="secret" id={null} actions={SECRET_ACTIONS} />
      <p role="status" data-testid="secrets-status" className="text-label text-muted-foreground empty:-mt-3">
        {status}
      </p>
      {sheet ? (
        <SecretSheet
          replacing={sheet.replacing}
          secrets={secrets ?? []}
          onReplace={(secretName) => setSheet({ replacing: secretName })}
          onClose={() => setSheet(null)}
          onSaved={saved}
          onTaken={() => void load()}
        />
      ) : null}
      {accessOf ? (
        <Dialog open onOpenChange={(open) => (open ? undefined : setAccessOf(null))}>
          <DialogContent className="max-w-xl">
            <DialogHeader>
              <DialogTitle>Access to {accessOf}</DialogTitle>
              <DialogDescription>Who holds which relation on this secret. Its value is never shown.</DialogDescription>
            </DialogHeader>
            <ResourceAccessPanel kind="secret" id={accessOf} />
          </DialogContent>
        </Dialog>
      ) : null}
      {deleting ? (
        <ConfirmDialog
          title={`Delete ${deleting}?`}
          description={deleteDescription(secrets?.find((secret) => secret.name === deleting))}
          confirmLabel="Delete"
          destructive
          busy={deleteBusy}
          error={deleteError}
          onConfirm={() => void remove(deleting)}
          onCancel={() => setDeleting(null)}
          fallbackFocus={() => headingRef.current}
        />
      ) : null}
    </section>
  );
}
