"use client";

import React, { useCallback, useEffect, useState } from "react";
import { ApiError } from "@/lib/api";
import { loadCapabilities, membersAreOpen, type IamCapabilities } from "@/lib/iam";
import {
  changeMemberRole, inviteMember, listMembers, MEMBER_ROLES, primaryRole, removeMember, type Member, type MemberRole,
} from "@/lib/members";
import { Badge } from "@/components/ui/Badge";
import { statusLabel } from "@/lib/format";
import { Button } from "@/components/ui/Button";
import { Sheet, SheetBody, SheetContent, SheetFooter, SheetHeader } from "@/components/ui/Sheet";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import { Plus } from "lucide-react";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { DataList, type DataListColumn } from "@/components/shared/DataList";

const inputClass =
  "h-8 min-w-0 rounded-md border border-border bg-surface px-2 text-label text-foreground placeholder:text-muted-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring disabled:opacity-60";

function message(reason: unknown): string {
  if (reason instanceof ApiError) {
    if (reason.status === 404) return "Members are not available to you.";
    return reason.message;
  }
  return reason instanceof Error ? reason.message : "The request failed.";
}

/** Invite (or add) a person by e-mail and role. Mounted only while open, so closing it drops what was typed. */
function InviteMemberSheet({ canCreate, onClose, onInvited }: { canCreate: boolean; onClose: () => void; onInvited: () => void }) {
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<MemberRole>("viewer");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const title = canCreate ? "Invite member" : "Add member";

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (saving || !email.trim()) return;
    setSaving(true);
    setError(null);
    try {
      await inviteMember(email, role);
      onInvited();
    } catch (reason) {
      setError(message(reason));
      setSaving(false);
    }
  };

  return (
    <Sheet open onOpenChange={(open) => { if (!open && !saving) onClose(); }}>
      <SheetContent size="md" data-testid="member-sheet">
        <SheetHeader title={title} description="The role says what they may do in this tenant." />
        <form onSubmit={submit} aria-label={title} data-testid="members-invite" className="flex min-h-0 min-w-0 flex-1 flex-col">
          <SheetBody className="flex flex-col gap-4">
            <label className="flex min-w-0 flex-col gap-1 text-caption text-muted-foreground" htmlFor="member-email">
              E-mail
              <input id="member-email" type="email" required className={`${inputClass} w-full`} value={email} onChange={(e) => setEmail(e.target.value)} placeholder="name@example.com" />
            </label>
            <label className="flex min-w-0 flex-col gap-1 text-caption text-muted-foreground" htmlFor="member-role">
              Role
              <select id="member-role" className={inputClass} value={role} onChange={(e) => setRole(e.target.value as MemberRole)}>
                {MEMBER_ROLES.map((r) => <option key={r} value={r}>{r}</option>)}
              </select>
            </label>
            {error ? <p role="alert" data-testid="members-invite-error" className="text-label text-destructive-text">{error}</p> : null}
          </SheetBody>
          <SheetFooter>
            <Button type="button" variant="ghost" onClick={onClose} disabled={saving}>Cancel</Button>
            <Button type="submit" variant="primary" data-testid="members-invite-submit" disabled={saving || !email.trim()}>{canCreate ? "Invite" : "Add member"}</Button>
          </SheetFooter>
        </form>
      </SheetContent>
    </Sheet>
  );
}

/**
 * The Settings "Members" tab (design 7.3): the tenant's members and their roles, from the membership source.
 * The source's name and notes are what it declares.
 * Invite, change a role, remove; the last admin cannot be demoted or removed (the API refuses, the message is shown).
 * Read only ("managed in <IdP>") when the source is not mutable. Under the transitional policy engine every user is
 * an admin, so the page is open to everyone and says so.
 */
export function MembersSection() {
  const [caps, setCaps] = useState<IamCapabilities | null>(null);
  const [members, setMembers] = useState<Member[]>([]);
  const [mutable, setMutable] = useState(false);
  const [canCreate, setCanCreate] = useState(true);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [inviting, setInviting] = useState(false);
  const [removing, setRemoving] = useState<Member | null>(null);
  const [removeError, setRemoveError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    setLoadError(null);
    try {
      const list = await listMembers();
      setMembers(list.items);
      setMutable(list.mutable);
      setCanCreate(list.canCreateUsers);
    } catch (reason) {
      setLoadError(message(reason));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadCapabilities().then(setCaps).catch(() => undefined);
    void load();
  }, [load]);

  const run = async (key: string, action: () => Promise<unknown>): Promise<boolean> => {
    setBusy(key);
    setError(null);
    try {
      await action();
      await load();
      return true;
    } catch (reason) {
      setError(message(reason));
      return false;
    } finally {
      setBusy(null);
    }
  };

  const idp = caps?.membership?.display_name || caps?.membership?.name || "the identity provider";
  const about = caps?.membership?.about || `Changes are made in ${idp}, the single source of truth.`;
  const readOnlyNote = caps?.membership?.read_only_note || `Read only: members are managed in ${idp}.`;
  const nameOf = (member: Member) => member.email ?? member.id;
  const matches = (member: Member, query: string) => {
    const q = query.toLowerCase();
    // The roles the row shows: the chosen one when it can be changed, all of them otherwise.
    const roles = mutable ? [primaryRole(member) || "none"] : [member.roles.join(", ") || "none"];
    return [nameOf(member), member.display_name ?? "", ...roles].some((text) => text.toLowerCase().includes(q));
  };
  const columns: DataListColumn<Member>[] = [
    {
      id: "member",
      header: "Member",
      sortable: true,
      sortValue: nameOf,
      cell: (member) => (
        <span className="block min-w-40 break-all">
          <span className="font-medium text-foreground">{nameOf(member)}</span>
          {member.display_name && member.display_name !== member.email ? <span className="block text-caption text-muted-foreground">{member.display_name}</span> : null}
        </span>
      ),
    },
    {
      id: "role",
      header: "Role",
      sortable: true,
      sortValue: (member) => primaryRole(member),
      cell: (member) =>
        mutable ? (
          <select
            aria-label={`Role of ${nameOf(member)}`}
            data-testid="member-role"
            className={inputClass}
            value={primaryRole(member)}
            disabled={busy !== null}
            onChange={(e) => void run(member.id, () => changeMemberRole(member.id, e.target.value as MemberRole))}
          >
            {primaryRole(member) === "" ? <option value="" disabled>none</option> : null}
            {MEMBER_ROLES.map((r) => <option key={r} value={r}>{r}</option>)}
          </select>
        ) : (
          <span data-testid="member-role-text">{member.roles.join(", ") || "none"}</span>
        ),
    },
    { id: "status", header: "Status", sortable: true, sortValue: (member) => member.status, cell: (member) => <Badge variant={member.status === "active" ? "success" : "warning"}>{statusLabel(member.status)}</Badge> },
    ...(mutable
      ? [{
          id: "actions",
          header: <span className="sr-only">Actions</span>,
          align: "end",
          cell: (member) => (
            <Button type="button" variant="ghost" size="sm" data-testid="member-remove" aria-label={`Remove ${nameOf(member)}`} disabled={busy !== null} onClick={() => { setRemoveError(null); setRemoving(member); }}>Remove</Button>
          ),
        } satisfies DataListColumn<Member>]
      : []),
  ];
  return (
    <section aria-labelledby="settings-members" data-testid="settings-members" className="flex min-w-0 flex-col gap-3 rounded-lg border border-border p-4">
      <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
        <div className="flex min-w-0 flex-1 basis-48 flex-col gap-1">
          <h2 id="settings-members" className="text-title font-semibold text-foreground">Members</h2>
          <p className="text-label text-muted-foreground">
            Who can sign in to this tenant and what they may do: admin (everything), editor (build and run), viewer (read).{" "}
            {about}
          </p>
          {membersAreOpen(caps) ? (
            <p data-testid="members-open-notice" className="text-label text-muted-foreground">
              Access is open for now: every signed-in user acts as an admin until a policy engine is configured, so roles are recorded but not yet enforced.
            </p>
          ) : null}
          {!loading && !mutable && !error && !loadError ? (
            <p data-testid="members-readonly" className="text-label text-muted-foreground">{readOnlyNote}</p>
          ) : null}
          {mutable && !canCreate ? (
            <p data-testid="members-no-create" className="text-label text-muted-foreground">
              New users cannot be created from here for this organisation. Create the person in the {idp} console first, then add
              them here with the same e-mail address and give them a role.
            </p>
          ) : null}
        </div>
        {mutable ? (
          <Button variant="primary" size="sm" data-testid="members-invite-open" onClick={() => setInviting(true)}>
            <Plus strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />
            {canCreate ? "Invite member" : "Add member"}
          </Button>
        ) : null}
      </div>
      {error ? <p role="alert" data-testid="members-error" className="text-label text-destructive-text">{error}</p> : null}
      <DataList<Member>
        label="Members"
        testId="members-table"
        rows={members}
        columns={columns}
        getRowId={(member) => member.id}
        getRowTestId={() => "member-row"}
        getRowProps={(member) => ({ "data-member-id": member.id })}
        searchPlaceholder={members.length > 0 && !loadError ? "Search by name, e-mail or role" : undefined}
        searchLabel="Search members"
        filterRow={matches}
        noMatchText="No member matches the search."
        loading={loading}
        error={loadError}
        errorTestId="members-error"
        onRetry={() => void load()}
        empty={{ title: "No members yet.", testId: "members-empty" }}
      />
      {inviting ? (
        <InviteMemberSheet
          canCreate={canCreate}
          onClose={() => setInviting(false)}
          onInvited={() => {
            setInviting(false);
            void load();
          }}
        />
      ) : null}
      {removing ? (
        <ConfirmDialog
          title={`Remove ${removing.email ?? removing.id}?`}
          description="They lose access to this tenant at once. The last admin cannot be removed."
          confirmLabel="Remove"
          destructive
          busy={busy === removing.id}
          error={removeError}
          onCancel={() => setRemoving(null)}
          onConfirm={() => {
            const target = removing;
            setBusy(target.id);
            setRemoveError(null);
            removeMember(target.id)
              .then(async () => {
                setRemoving(null);
                await load();
              })
              .catch((reason) => setRemoveError(message(reason)))
              .finally(() => setBusy(null));
          }}
        />
      ) : null}
    </section>
  );
}
