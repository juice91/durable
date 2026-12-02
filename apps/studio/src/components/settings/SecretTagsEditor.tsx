"use client";

import React, { useId, useState } from "react";
import { Button } from "@/components/ui/Button";
import { parseTags } from "@/lib/secrets";

/** Edits one secret's tags in place. The value is not shown, asked for or sent. */
export function SecretTagsEditor({ name, tags, onSave, onCancel }: { name: string; tags: string[]; onSave: (tags: string[]) => Promise<void>; onCancel: () => void }) {
  const id = useId();
  const [text, setText] = useState(tags.join(", "));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const save = async (event: React.FormEvent) => {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await onSave(parseTags(text));
    } catch (reason: unknown) {
      setError(reason instanceof Error && reason.message ? reason.message : "The tags could not be saved");
      setBusy(false);
    }
  };

  return (
    <form onSubmit={save} className="flex w-full min-w-0 flex-wrap items-end gap-2">
      <div className="min-w-0 flex-1 space-y-1">
        <label htmlFor={id} className="block text-sm font-medium text-foreground">
          Tags of {name}
        </label>
        <input id={id} value={text} onChange={(event) => setText(event.target.value)} autoComplete="off" data-1p-ignore data-lpignore="true" data-form-type="other" spellCheck={false} className="w-full rounded-md border border-input bg-background px-3 py-2 font-mono text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" />
      </div>
      <Button type="submit" variant="primary" size="sm" disabled={busy}>
        Save tags
      </Button>
      <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={onCancel}>
        Cancel
      </Button>
      {error ? (
        <p role="alert" className="w-full text-label text-destructive-text">
          {error}
        </p>
      ) : null}
    </form>
  );
}
