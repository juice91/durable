"use client";

import React, { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/Button";
import { Sheet, SheetBody, SheetContent, SheetFooter, SheetHeader } from "@/components/ui/Sheet";
import { usePermissions } from "@/lib/permissions";
import { isNameTaken, parseTags, putSecret, type SecretInfo } from "@/lib/secrets";

const inputClass = "w-full rounded-md border border-input bg-background px-3 py-2 font-mono text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

/** The names of what refers to the secret, as far as the list knows. */
export function referringNames(secret: SecretInfo | undefined): string[] {
  if (secret?.usages) return secret.usages.filter((use) => !use.archived).map((use) => use.name);
  return (secret?.used_by ?? []).map((user) => user.name);
}

/** Add found the typed name in the list: offers Replace value to whoever may edit that secret. */
function ExistingSecretNotice({ name, onReplace }: { name: string; onReplace: () => void }) {
  const permissions = usePermissions("secret", name, ["edit"]);
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-2">
      <p role="alert" data-testid="secrets-form-exists" className="min-w-0 break-words text-label text-destructive-text">
        A secret named {name} already exists.
      </p>
      {!permissions.loading && permissions.can("edit") ? (
        <Button type="button" variant="secondary" size="sm" onClick={onReplace}>
          Replace its value
        </Button>
      ) : null}
    </div>
  );
}

/**
 * Add a secret, or replace one's value (`replacing`, whose name is fixed and whose tags and access
 * stay). Mounted only while open, so closing it drops whatever was typed.
 */
export function SecretSheet({
  replacing,
  secrets,
  onReplace,
  onClose,
  onSaved,
  onTaken,
}: {
  replacing: string | null;
  secrets: SecretInfo[];
  onReplace: (name: string) => void;
  onClose: () => void;
  onSaved: (name: string, restarted: string[]) => void;
  /** The API refused an Add because the name was created elsewhere: the list is out of date. */
  onTaken: () => void;
}) {
  const [name, setName] = useState("");
  const [value, setValue] = useState("");
  const [tags, setTags] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The name the API said is in use, which the loaded list may not show (yet).
  const [refused, setRefused] = useState<string | null>(null);
  const formRef = useRef<HTMLFormElement>(null);
  const valueRef = useRef<HTMLInputElement>(null);

  // Switching from Add removes the button that had focus.
  useEffect(() => {
    if (replacing) valueRef.current?.focus();
  }, [replacing]);

  const target = replacing ?? name.trim();
  const taken = replacing === null && (refused === target || secrets.some((secret) => secret.name === target));
  const referring = replacing ? referringNames(secrets.find((secret) => secret.name === replacing)) : [];
  const verb = replacing ? "Replace value" : "Add secret";

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (saving || taken || !target || !value) return;
    setSaving(true);
    setError(null);
    try {
      // Add only creates, so a name created since the list was loaded is never replaced. A replace
      // sends no tags, so the stored ones are kept.
      const { restarted } = await (replacing ? putSecret(target, value) : putSecret(target, value, parseTags(tags), { createOnly: true }));
      // Clear what was typed and reset the DOM form as well: a browser password manager may have
      // autofilled the inputs behind React, and the value must never linger on screen.
      setValue("");
      formRef.current?.reset();
      onSaved(target, restarted);
    } catch (reason: unknown) {
      if (!replacing && isNameTaken(reason)) {
        setRefused(target);
        onTaken();
      } else {
        // The message is built from the response, never from what was typed.
        setError(reason instanceof Error && reason.message ? reason.message : "The secret could not be saved");
      }
      setValue("");
      setSaving(false);
    }
  };

  return (
    <Sheet open onOpenChange={(open) => { if (!open && !saving) onClose(); }}>
      <SheetContent size="md" data-testid="secret-sheet">
        <SheetHeader
          title={replacing ? `Replace the value of ${replacing}` : "Add secret"}
          description={replacing ? "The old value stops being used. Tags and access stay." : "The value is stored encrypted and never shown again."}
        />
        <form ref={formRef} onSubmit={submit} aria-label={verb} data-testid="secrets-form" className="flex min-h-0 min-w-0 flex-1 flex-col">
          <SheetBody className="flex flex-col gap-4">
            {referring.length > 0 ? (
              <p data-testid="secrets-form-used-by" className="break-words text-label text-muted-foreground">
                Used by {referring.join(", ")}.
              </p>
            ) : null}
            {replacing ? null : (
              <div className="space-y-1">
                <label htmlFor="secret-name" className="block text-sm font-medium text-foreground">
                  Secret name
                </label>
                <input id="secret-name" name="secret-ref-name" value={name} onChange={(e) => setName(e.target.value)} autoComplete="off" data-1p-ignore data-lpignore="true" data-form-type="other" spellCheck={false} placeholder="slack-token" className={inputClass} />
              </div>
            )}
            {taken ? <ExistingSecretNotice name={target} onReplace={() => { setError(null); onReplace(target); }} /> : null}
            <div className="space-y-1">
              <label htmlFor="secret-value" className="block text-sm font-medium text-foreground">
                Secret value
              </label>
              <input ref={valueRef} id="secret-value" name="secret-ref-value" type="password" value={value} onChange={(e) => setValue(e.target.value)} autoComplete="new-password" data-1p-ignore data-lpignore="true" data-form-type="other" spellCheck={false} className={inputClass} />
            </div>
            {replacing ? null : (
              <div className="space-y-1">
                <label htmlFor="secret-tags" className="block text-sm font-medium text-foreground">
                  Tags (optional)
                </label>
                <input id="secret-tags" name="secret-ref-tags" value={tags} onChange={(e) => setTags(e.target.value)} autoComplete="off" data-1p-ignore data-lpignore="true" data-form-type="other" spellCheck={false} placeholder="env:prod, team:data" aria-describedby="secret-tags-help" className={inputClass} />
                <p id="secret-tags-help" className="text-caption text-muted-foreground">
                  Words or key:value, separated by commas. Never put a value here.
                </p>
              </div>
            )}
            {error ? (
              <p role="alert" data-testid="secrets-form-error" className="text-label text-destructive-text">
                {error}
              </p>
            ) : null}
          </SheetBody>
          <SheetFooter>
            <Button type="button" variant="ghost" onClick={onClose} disabled={saving}>
              Cancel
            </Button>
            <Button type="submit" variant="primary" disabled={saving || taken || !target || !value}>
              {verb}
            </Button>
          </SheetFooter>
        </form>
      </SheetContent>
    </Sheet>
  );
}
