"use client";

import React, { useEffect, useId, useRef, useState } from "react";
import { Plus, Trash2 } from "lucide-react";
import { ApiError } from "@/lib/api";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import { MAX_REDIRECT_URIS, updateOAuthClient, type ClientScope, type OAuthClient, type OAuthClientPatch } from "@/lib/oauthClients";
import { Button } from "@/components/ui/Button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/Dialog";
import { IconButton } from "@/components/ui/IconButton";
import { alertClass, fieldClass, hintClass, labelClass, ScopeCheckboxes, SCOPES } from "./oauthClientFields";

const FIELDS = ["name", "redirect_uris", "allowed_scopes"] as const;
type Field = (typeof FIELDS)[number];
type Errors = Partial<Record<Field | "form", string>>;

const same = (a: string[], b: string[]) => a.length === b.length && a.every((item, i) => item === b[i]);

/** The server's refusal, each message at the field it names; one it names no field for is the form's. */
function refusalOf(reason: unknown): Errors {
  const errors: Errors = {};
  if (reason instanceof ApiError) {
    for (const { loc, msg } of reason.details) {
      const field = FIELDS.find((name) => loc.includes(name));
      if (field) errors[field] = errors[field] ? `${errors[field]} ${msg}` : msg;
    }
  }
  if (Object.keys(errors).length === 0) errors.form = reason instanceof Error && reason.message ? reason.message : "The client could not be saved";
  return errors;
}

interface Props {
  client: OAuthClient;
  onSaved: (client: OAuthClient) => void;
  /** The API says the client no longer exists. */
  onGone: () => void;
  onClose: () => void;
}

/**
 * "Edit a client": its name, redirect URIs and scopes, filled with what it has. Save sends only what changed, so an
 * untouched field cannot overwrite someone else's edit. Mounted while open.
 */
export function EditOAuthClientDialog({ client, onSaved, onGone, onClose }: Props) {
  const id = useId();
  const nextKey = useRef(client.redirect_uris.length);
  const [name, setName] = useState(client.name);
  const [uris, setUris] = useState(() => client.redirect_uris.map((value, key) => ({ key, value })));
  const [scopes, setScopes] = useState<ClientScope[]>(() => SCOPES.filter((s) => client.allowed_scopes.includes(s)));
  const [saving, setSaving] = useState(false);
  const [errors, setErrors] = useState<Errors>({});
  // The redirect URI row to focus after a row was added or removed (-1: the Add button).
  const [focusRow, setFocusRow] = useState<number | null>(null);
  const rowsRef = useRef<HTMLUListElement>(null);
  const addRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (focusRow === null) return;
    const input = rowsRef.current?.querySelectorAll("input")[focusRow];
    (input ?? addRef.current)?.focus();
    setFocusRow(null);
  }, [focusRow]);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (saving) return;
    const newName = name.trim();
    const newUris = Array.from(new Set(uris.map((row) => row.value.trim()).filter(Boolean)));
    const missing: Errors = {};
    if (!newName) missing.name = "Give the client a name.";
    if (newUris.length === 0) missing.redirect_uris = "Give at least one redirect URI.";
    if (scopes.length === 0) missing.allowed_scopes = "Pick at least one scope.";
    setErrors(missing);
    if (Object.keys(missing).length > 0) return;

    const patch: OAuthClientPatch = {};
    if (newName !== client.name) patch.name = newName;
    if (!same(newUris, client.redirect_uris)) patch.redirect_uris = newUris;
    if (!same(scopes, SCOPES.filter((s) => client.allowed_scopes.includes(s)))) patch.allowed_scopes = scopes;
    if (Object.keys(patch).length === 0) return onClose();

    setSaving(true);
    try {
      onSaved(await updateOAuthClient(client.id, patch));
    } catch (reason: unknown) {
      if (reason instanceof ApiError && reason.status === 404) return onGone();
      setErrors(refusalOf(reason));
      setSaving(false);
    }
  };

  const errorId = (field: Field) => `${id}-${field}-error`;
  const describedBy = (field: Field, hint: string) => (errors[field] ? `${hint} ${errorId(field)}` : hint);
  const fieldError = (field: Field) =>
    errors[field] ? (
      <p id={errorId(field)} role="alert" className="text-caption text-destructive-text" data-testid="oauth-client-edit-field-error" data-field={field}>{errors[field]}</p>
    ) : null;

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !saving) onClose(); }}>
      <DialogContent data-testid="oauth-client-edit-dialog">
        <DialogHeader>
          <DialogTitle>Edit {client.name}</DialogTitle>
          <DialogDescription>The client id and how it authenticates stay the same, so people already connected stay connected.</DialogDescription>
        </DialogHeader>
        <form onSubmit={(event) => void submit(event)} aria-label={`Edit ${client.name}`} noValidate className="min-w-0 space-y-4">
          <div className="space-y-1">
            <label htmlFor={`${id}-name`} className={labelClass}>Name</label>
            <input id={`${id}-name`} value={name} maxLength={80} required onChange={(e) => setName(e.target.value)} aria-invalid={errors.name ? true : undefined} aria-describedby={describedBy("name", `${id}-name-hint`)} className={fieldClass} />
            <p id={`${id}-name-hint`} className={hintClass}>People see this name when they approve a connection.</p>
            {fieldError("name")}
          </div>
          <fieldset className="min-w-0 space-y-1">
            <legend className={labelClass}>Redirect URIs</legend>
            <ul ref={rowsRef} className="min-w-0 space-y-1">
              {uris.map((row, index) => (
                <li key={row.key} className="flex min-w-0 items-center gap-1">
                  <input
                    aria-label={`Redirect URI ${index + 1}`}
                    aria-invalid={errors.redirect_uris ? true : undefined}
                    aria-describedby={describedBy("redirect_uris", `${id}-uris-hint`)}
                    value={row.value}
                    onChange={(e) => setUris(uris.map((r) => (r.key === row.key ? { ...r, value: e.target.value } : r)))}
                    className={`${fieldClass} font-mono`}
                  />
                  <IconButton
                    label={`Remove redirect URI ${index + 1}`}
                    size="sm"
                    tooltip={false}
                    icon={<Trash2 strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />}
                    onClick={() => {
                      setUris(uris.filter((r) => r.key !== row.key));
                      setFocusRow(Math.min(index, uris.length - 2));
                    }}
                  />
                </li>
              ))}
            </ul>
            <Button
              ref={addRef}
              variant="secondary"
              size="sm"
              disabled={uris.length >= MAX_REDIRECT_URIS}
              onClick={() => {
                setUris([...uris, { key: nextKey.current++, value: "" }]);
                setFocusRow(uris.length);
              }}
            >
              <Plus strokeWidth={ICON_STROKE_WIDTH} aria-hidden="true" />
              Add redirect URI
            </Button>
            <p id={`${id}-uris-hint`} className={hintClass}>Exact, https. Removing one stops sign-ins that are waiting on it; existing connections keep working.</p>
            {fieldError("redirect_uris")}
          </fieldset>
          <fieldset className="min-w-0 space-y-1" aria-describedby={describedBy("allowed_scopes", `${id}-scopes-hint`)}>
            <legend className={labelClass}>Scopes it may ask for</legend>
            <ScopeCheckboxes selected={scopes} onChange={setScopes} />
            <p id={`${id}-scopes-hint`} className={hintClass}>Removing a scope takes it from existing connections at their next request. Adding one gives them nothing until they connect again.</p>
            {fieldError("allowed_scopes")}
          </fieldset>
          {errors.form ? <p role="alert" className={alertClass} data-testid="oauth-client-edit-error">{errors.form}</p> : null}
          <DialogFooter>
            <Button variant="secondary" onClick={onClose} disabled={saving}>Cancel</Button>
            <Button type="submit" variant="primary" disabled={saving}>{saving ? "Saving…" : "Save"}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
