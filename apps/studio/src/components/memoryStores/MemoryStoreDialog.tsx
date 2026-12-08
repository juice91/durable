"use client";

import React, { useId, useState } from "react";
import { EmbeddingModelPicker, pickedModelId, useEmbeddingModels } from "@/components/knowledge/EmbeddingModelPicker";
import { alertClass, fieldClass, hintClass, labelClass } from "@/components/knowledge/knowledgeUi";
import { ConflictNotice } from "@/components/shared/ConflictNotice";
import { Button } from "@/components/ui/Button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/Dialog";
import { createMemoryStore, updateMemoryStore, type MemoryStore } from "@/lib/memoryStores";
import { useConflict } from "@/lib/useConflict";

export interface MemoryStoreDialogProps {
  /** The store being edited; null creates one. */
  store: MemoryStore | null;
  onSaved: (store: MemoryStore) => void;
  onClose: () => void;
}

/**
 * "New memory store" (name, description, embedding model) and "Edit memory store" (name and description, saved with
 * `If-Match`; a stale save offers Reload or Overwrite). Mounted while open.
 */
export function MemoryStoreDialog({ store, onSaved, onClose }: MemoryStoreDialogProps) {
  const id = useId();
  const [name, setName] = useState(store?.name ?? "");
  const [description, setDescription] = useState(store?.description ?? "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const conflict = useConflict<MemoryStore>({ onSaved: (saved) => onSaved(saved as MemoryStore) });
  const { models, status, error: modelsError, reload } = useEmbeddingModels();
  const [choice, setChoice] = useState("");
  const [wildcardName, setWildcardName] = useState("");
  const modelId = pickedModelId(models, choice, wildcardName);
  const title = store === null ? "New memory store" : "Edit memory store";
  const canSave = name.trim().length > 0 && !saving && (store !== null || modelId !== null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!canSave) return;
    setSaving(true);
    setError(null);
    const fields = { name: name.trim(), description: description.trim() || null };
    try {
      const saved = await conflict.guard(() =>
        store === null ? createMemoryStore({ ...fields, embedding_model: modelId! }) : updateMemoryStore(store.id, fields),
      );
      if (saved) onSaved(saved);
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "The memory store could not be saved");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !saving) onClose(); }}>
      <DialogContent data-testid="memory-store-dialog">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>Agents you grant can save facts here and recall each other&apos;s.</DialogDescription>
        </DialogHeader>
        <form onSubmit={(event) => void submit(event)} className="min-w-0 space-y-4" aria-label={title}>
          {error ? <p role="alert" data-testid="memory-store-dialog-error" className={alertClass}>{error}</p> : null}
          <ConflictNotice
            state={conflict}
            onReload={(current) => {
              if (!current) return;
              setName(current.name);
              setDescription(current.description ?? "");
            }}
          />
          <div className="space-y-1">
            <label htmlFor={`${id}-name`} className={labelClass}>Name</label>
            <input id={`${id}-name`} value={name} maxLength={100} required onChange={(event) => setName(event.target.value)} className={fieldClass} placeholder="Customer facts" />
            <p className={hintClass}>Agents name the store by this in their tools; one line, up to 100 characters.</p>
          </div>
          <div className="space-y-1">
            <label htmlFor={`${id}-description`} className={labelClass}>Description <span className="font-normal text-muted-foreground">(optional)</span></label>
            <textarea id={`${id}-description`} value={description} maxLength={2000} rows={3} onChange={(event) => setDescription(event.target.value)} className={fieldClass} placeholder="What belongs here, so agents know when to use it." />
          </div>
          {store === null ? (
            <EmbeddingModelPicker
              models={models}
              status={status}
              error={modelsError}
              onRetry={reload}
              choice={choice}
              onChoiceChange={setChoice}
              wildcardName={wildcardName}
              onWildcardNameChange={setWildcardName}
              disabled={saving}
              hint="Every record is embedded with it; it cannot be changed later."
              testId="memory-store-embedding-model"
              nameTestId="memory-store-embedding-model-name"
            />
          ) : null}
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={onClose} disabled={saving}>Cancel</Button>
            <Button type="submit" variant="primary" disabled={!canSave} data-testid="memory-store-submit">
              {saving ? "Saving…" : store === null ? "Create memory store" : "Save"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
