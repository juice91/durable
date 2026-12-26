"use client";

import { PermissionNotice } from "@/components/access/PermissionNotice";
import { Can, useCan } from "@/lib/permissions";
import { CopyButton } from "@/components/ui/CopyButton";
import React, { useCallback, useEffect, useRef, useState } from "react";
import { Plus } from "lucide-react";
import { ApiError } from "@/lib/api";
import { API_KEY_STATUS_LABELS, apiKeys, describeAccess, hasManageScope, hasOtlpScope, type ApiKey, type ApiKeyStatus } from "@/lib/apiKeys";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import { connectionLabel, grantStatus, listAllGrants, revokeMyGrant, scopeText, type OAuthGrant } from "@/lib/oauthConsent";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { cn } from "@/lib/cn";
import { DataList, type DataListColumn } from "@/components/shared/DataList";
import { Badge, type BadgeProps } from "@/components/ui/Badge";
import { DateTime } from "@/components/shared/DateTime";
import { Button } from "@/components/ui/Button";
import { toast } from "@/components/ui/Toaster";
import { ApiKeyCreateDialog } from "./ApiKeyCreateDialog";
import { McpConnectPanel } from "./McpConnectPanel";
import { OtlpConnectPanel } from "./OtlpConnectPanel";

/** What "why can't I?" asks about on the key list. */
const KEY_ACTIONS = ["create"] as const;

/** The section's element id: Connect (AG-UI) links to `/settings#api-keys`. */
export const API_KEYS_SECTION_ID = "api-keys";

const STATUS_VARIANT: Record<ApiKeyStatus, BadgeProps["variant"]> = { active: "success", revoked: "neutral", expired: "warning" };

/** The key-revoke dialog's text: the ordinary warning, and for a connection's key which connections it cuts. */
function revokeDescription(key: ApiKey, grants: OAuthGrant[]): string {
  const base = "Every request that uses this key is refused from now on, and open streams close within a minute. This cannot be undone.";
  const cut = key.oauth_active_grants ?? 0;
  if (cut === 0) return base;
  const names = grants.filter((g) => g.backing_key_id === key.id && grantStatus(g) === "active").map(connectionLabel);
  const which = names.length > 0 ? `: ${names.join(", ")}` : "";
  return `This key backs ${cut} connection${cut === 1 ? "" : "s"}${which}. Revoking it ends ${cut === 1 ? "that connection" : "those connections"}, and the chat product is signed out at its next request. ${base}`;
}

function errorText(reason: unknown, fallback: string): string {
  return reason instanceof Error && reason.message ? reason.message : fallback;
}

/** One chat-product connection under the key that backs it: who, what it may do, when, and its own Disconnect. */
function GrantItem({ grant, onEnd }: { grant: OAuthGrant; onEnd: (grant: OAuthGrant) => void }) {
  const state = grantStatus(grant);
  return (
    <li data-testid="api-key-grant" data-grant={grant.id} className="flex min-w-0 flex-wrap items-start justify-between gap-x-4 gap-y-1 rounded-md border border-border bg-muted/30 p-2">
      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="min-w-0 break-words text-label font-medium text-foreground" data-testid="api-key-grant-label">{connectionLabel(grant)}</span>
        <span className="min-w-0 break-words text-caption text-foreground">{grant.scopes.map(scopeText).join("; ")}</span>
        <span className="text-caption text-muted-foreground">
          Connected <DateTime iso={grant.created_at} /> · Last used <DateTime iso={grant.last_used_at} /> · {state === "revoked" ? <>Ended <DateTime iso={grant.revoked_at} /></> : <>Expires <DateTime iso={grant.expires_at} /></>}
        </span>
      </div>
      {state === "active" ? (
        <Button variant="secondary" size="sm" onClick={() => onEnd(grant)} aria-label={`Disconnect ${connectionLabel(grant)}`} data-testid="api-key-grant-revoke">
          Disconnect
        </Button>
      ) : null}
    </li>
  );
}

/** The name cell: the key's name, its badges, its prefix, and the chat connections it backs. */
function KeyName({ apiKey, grants, onEndGrant }: { apiKey: ApiKey; grants: OAuthGrant[]; onEndGrant: (grant: OAuthGrant) => void }) {
  const connection = Boolean(apiKey.oauth_grant_id);
  return (
    <div className={cn("flex flex-col gap-1", connection && grants.length > 0 ? "min-w-48" : "min-w-32")}>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <span className="min-w-0 text-label font-medium text-foreground [overflow-wrap:anywhere]">{apiKey.name}</span>
        {badgesOf(apiKey).map((badge) => (
          <Badge key={badge.id} variant="info" data-testid={badge.testId}>
            {badge.label}
          </Badge>
        ))}
      </div>
      {connection ? (
        <p className="text-caption text-muted-foreground" data-testid="api-key-connection-note">
          Made by a chat product&apos;s sign-in, not by a person. It has no key to copy; the connection below ends when this key is revoked.
        </p>
      ) : (
        <span className="flex min-w-0 items-center gap-1">
          <span className="min-w-0 break-all font-mono text-caption text-muted-foreground" data-testid="api-key-prefix">
            {apiKey.prefix}…
          </span>
          <CopyButton text={apiKey.prefix} label="key prefix" />
        </span>
      )}
      {connection && grants.length > 0 ? (
        <ul aria-label={`Connections of ${apiKey.name}`} className="mt-1 flex min-w-0 flex-col gap-1.5" data-testid="api-key-grants">
          {grants.map((grant) => (
            <GrantItem key={grant.id} grant={grant} onEnd={onEndGrant} />
          ))}
        </ul>
      ) : null}
    </div>
  );
}

function badgesOf(apiKey: ApiKey): { id: string; label: string; testId: string }[] {
  return [
    apiKey.oauth_grant_id ? { id: "connection", label: "Connection", testId: "api-key-connection" } : null,
    hasOtlpScope(apiKey) ? { id: "otlp", label: "OTLP", testId: "api-key-otlp" } : null,
    hasManageScope(apiKey) ? { id: "manage", label: "Manage", testId: "api-key-manage" } : null,
  ].filter((badge) => badge !== null);
}

/** The search matches what the row shows: name, prefix, badges, access, origins and the connections' names. */
function matchesKey(apiKey: ApiKey, grants: OAuthGrant[], query: string): boolean {
  const q = query.toLowerCase();
  const shown = [
    apiKey.name,
    apiKey.oauth_grant_id ? "" : apiKey.prefix,
    ...badgesOf(apiKey).map((badge) => badge.label),
    describeAccess(apiKey),
    ...(apiKey.allowed_origins ?? []),
    ...(apiKey.oauth_grant_id ? grants.map(connectionLabel) : []),
  ];
  return shown.some((text) => text.toLowerCase().includes(q));
}

/**
 * Settings → API keys (AGUI.3 routes, D16): the tenant's keys, newest first, with Create and
 * Revoke. A new key's plaintext is shown once, in the create dialog; this list never has it.
 */
export function ApiKeysSection() {
  const mayCreate = useCan("api_key", null, "create");
  const [keys, setKeys] = useState<ApiKey[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [revoking, setRevoking] = useState<ApiKey | null>(null);
  const [revokeBusy, setRevokeBusy] = useState(false);
  const [revokeError, setRevokeError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  // The tenant's chat-product connections (an admin's list), by the key that backs each. Best effort: while MCP OAuth is
  // off, or when the list cannot be read, a backing key is still marked as a connection, just without its details.
  const [grants, setGrants] = useState<OAuthGrant[]>([]);
  const [endingGrant, setEndingGrant] = useState<OAuthGrant | null>(null);
  const [grantBusy, setGrantBusy] = useState(false);
  const [grantError, setGrantError] = useState<string | null>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  // Set when the dialog closes because the key was revoked: its Revoke button is about to go.
  const revokedRef = useRef(false);

  // Only the latest list request may write the list: an older answer (a slow first load, or the
  // reload after an earlier revoke) would otherwise hide a key just created or revoke state.
  const loadSeq = useRef(0);

  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      const listed = await apiKeys.list();
      if (seq !== loadSeq.current) return;
      setKeys(listed);
      setLoadError(null);
    } catch (reason: unknown) {
      if (seq !== loadSeq.current) return;
      setLoadError(errorText(reason, "Could not load API keys"));
    }
  }, []);

  const grantSeq = useRef(0);
  const loadGrants = useCallback(async () => {
    const seq = ++grantSeq.current;
    try {
      const listed = await listAllGrants();
      if (seq === grantSeq.current) setGrants(listed);
    } catch {
      if (seq === grantSeq.current) setGrants([]);
    }
  }, []);

  useEffect(() => {
    void load();
    void loadGrants();
  }, [load, loadGrants]);

  const onCreated = (key: ApiKey) => {
    setKeys((current) => [key, ...(current ?? []).filter((item) => item.id !== key.id)]);
    setStatus(`Key ${key.name} created.`);
    // Supersede any list request that started before the key existed, and fetch one that has it.
    void load();
  };

  const endGrant = async (grant: OAuthGrant) => {
    if (grantBusy) return;
    setGrantBusy(true);
    setGrantError(null);
    try {
      await revokeMyGrant(grant.id);
      revokedRef.current = true;
      setEndingGrant(null);
      setStatus(`${connectionLabel(grant)} is disconnected. Its next request is refused.`);
      toast.success("Connection ended");
      void load();
      void loadGrants();
    } catch (reason: unknown) {
      if (reason instanceof ApiError && reason.status === 404) {
        revokedRef.current = true;
        setEndingGrant(null);
        setStatus(`${connectionLabel(grant)} no longer exists.`);
        void load();
        void loadGrants();
      } else {
        setGrantError(errorText(reason, "The connection could not be ended"));
      }
    } finally {
      setGrantBusy(false);
    }
  };

  const revoke = async (key: ApiKey) => {
    if (revokeBusy) return;
    setRevokeBusy(true);
    setRevokeError(null);
    try {
      await apiKeys.revoke(key.id);
      revokedRef.current = true;
      setRevoking(null);
      setStatus(`Key ${key.name} revoked. Requests that use it are refused from now on.`);
      toast.success("Key revoked");
      if (key.oauth_grant_id) void loadGrants();
      // Not awaited: the busy state covers the DELETE only, so another key can be revoked while
      // this reload runs (the latest reload wins, see loadSeq).
      void load();
    } catch (reason: unknown) {
      if (reason instanceof ApiError && reason.status === 404) {
        revokedRef.current = true;
        setRevoking(null);
        setStatus(`Key ${key.name} no longer exists.`);
        void load();
      } else {
        setRevokeError(errorText(reason, "The key could not be revoked"));
      }
    } finally {
      setRevokeBusy(false);
    }
  };

  const grantsOf = (key: ApiKey) => grants.filter((g) => g.backing_key_id === key.id);
  const columns: DataListColumn<ApiKey>[] = [
    {
      id: "name",
      header: "Name",
      sortable: true,
      sortValue: (key) => key.name,
      cell: (key) => (
        <KeyName
          apiKey={key}
          grants={grantsOf(key)}
          onEndGrant={(grant) => {
            setGrantError(null);
            revokedRef.current = false;
            setEndingGrant(grant);
          }}
        />
      ),
    },
    {
      id: "status",
      header: "Status",
      sortable: true,
      sortValue: (key) => API_KEY_STATUS_LABELS[key.status],
      cell: (key) => (
        <Badge variant={STATUS_VARIANT[key.status]} data-testid="api-key-status">
          {API_KEY_STATUS_LABELS[key.status]}
        </Badge>
      ),
    },
    {
      id: "access",
      header: "Access",
      cell: (key) => (
        <span className="flex min-w-24 flex-col break-words">
          <span>{describeAccess(key)}</span>
          {key.allowed_origins && key.allowed_origins.length > 0 ? <span className="break-all text-caption text-muted-foreground">Origins: {key.allowed_origins.join(", ")}</span> : null}
        </span>
      ),
    },
    {
      id: "created",
      header: "Created",
      sortable: true,
      sortValue: (key) => key.created_at,
      // The other dates sit under it: columns of their own make the table scroll at 1280 px.
      cell: (key) => (
        <span className="flex flex-col">
          <DateTime iso={key.created_at} />
          <span className="whitespace-nowrap text-caption text-muted-foreground">Last used <DateTime iso={key.last_used_at} /></span>
          {key.expires_at ? <span className="whitespace-nowrap text-caption text-muted-foreground">Expires <DateTime iso={key.expires_at} /></span> : null}
          {key.revoked_at ? <span className="whitespace-nowrap text-caption text-muted-foreground">Revoked <DateTime iso={key.revoked_at} /></span> : null}
        </span>
      ),
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "end",
      cell: (key) =>
        key.status === "active" ? (
          <Can kind="api_key" id={key.id} action="revoke">
            <Button
              variant="secondary"
              size="sm"
              onClick={() => {
                setRevokeError(null);
                revokedRef.current = false;
                setRevoking(key);
              }}
              aria-label={`Revoke ${key.name}`}
              data-testid="api-key-revoke"
            >
              Revoke
            </Button>
          </Can>
        ) : null,
    },
  ];

  return (
    <section
      id={API_KEYS_SECTION_ID}
      aria-labelledby="settings-api-keys"
      data-testid="settings-api-keys"
      className="flex min-w-0 scroll-mt-4 flex-col gap-3 rounded-lg border border-border p-4"
    >
      <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
        <div className="flex min-w-0 flex-1 flex-col gap-1">
          <h2 id="settings-api-keys" ref={headingRef} tabIndex={-1} className="text-title font-semibold text-foreground outline-none">
            API keys
          </h2>
          <p className="text-label text-muted-foreground">
            Keys let third-party frontends (CopilotKit, any AG-UI client) run your published agents and workflows, and let MCP clients manage this workspace. Use them from a server, not a browser.
          </p>
        </div>
        {!mayCreate ? null : (
          <Button variant="primary" size="sm" onClick={() => setCreating(true)} data-testid="api-key-create">
            <Plus strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />
            Create key
          </Button>
        )}
      </div>
      <DataList<ApiKey>
        label="API keys"
        testId="api-keys-list"
        rows={keys ?? []}
        columns={columns}
        getRowId={(key) => key.id}
        getRowTestId={() => "api-key-row"}
        getRowProps={(key) => ({ "data-api-key": key.id })}
        searchPlaceholder={(keys ?? []).length > 0 && !loadError ? "Search by name, prefix or access" : undefined}
        searchLabel="Search API keys"
        filterRow={(key, query) => matchesKey(key, grantsOf(key), query)}
        noMatchText="No API key matches the search."
        loading={keys === null && !loadError}
        error={loadError}
        errorTestId="api-keys-error"
        onRetry={() => void load()}
        empty={{ title: "No keys yet.", testId: "api-keys-empty" }}
      />
      {mayCreate ? null : <PermissionNotice kind="api_key" id={null} actions={KEY_ACTIONS} />}
      <p role="status" className="text-label text-muted-foreground empty:-mt-3" data-testid="api-keys-status">
        {status}
      </p>
      <McpConnectPanel />
      <OtlpConnectPanel />
      {creating ? <ApiKeyCreateDialog onCreated={onCreated} onClose={() => setCreating(false)} /> : null}
      {endingGrant ? (
        <ConfirmDialog
          title={`Disconnect ${connectionLabel(endingGrant)}?`}
          description="Its tokens stop working at the next request, so the chat product is signed out of this workspace. Runs it already started keep going. The person can connect it again."
          confirmLabel="Disconnect"
          destructive
          busy={grantBusy}
          error={grantError}
          onConfirm={() => void endGrant(endingGrant)}
          onCancel={() => setEndingGrant(null)}
          fallbackFocus={() => headingRef.current}
          skipOpenerReturn={() => revokedRef.current}
        />
      ) : null}
      {revoking ? (
        <ConfirmDialog
          title={`Revoke ${revoking.name}?`}
          description={revokeDescription(revoking, grants)}
          confirmLabel="Revoke"
          destructive
          busy={revokeBusy}
          error={revokeError}
          onConfirm={() => void revoke(revoking)}
          onCancel={() => setRevoking(null)}
          fallbackFocus={() => headingRef.current}
          skipOpenerReturn={() => revokedRef.current}
        />
      ) : null}
    </section>
  );
}
