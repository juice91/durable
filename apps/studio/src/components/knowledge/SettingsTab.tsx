"use client";

import React, { useEffect, useId, useState } from "react";
import { Button } from "@/components/ui/Button";
import { chunkerVersionOf, pdfImagesOf, updateKnowledgeBase, type KnowledgeBaseDetail, type PdfImages } from "@/lib/knowledge";
import { alertClass, hintClass, noticeClass } from "./knowledgeUi";
import { ReextractDialog, reextractStartedText } from "./ReextractDialog";

/** The published page that describes the estimate command and its output (docs/knowledge/images.md). */
export const IMAGE_DOCS_URL = "https://juice91.github.io/durable/guides/knowledge-images/#turning-it-on-for-a-catalogue";

const MODES: ReadonlyArray<{ value: PdfImages; label: string; description: string }> = [
  { value: "off", label: "Off", description: "No images are taken from PDFs. Images already indexed stay until their documents are re-extracted." },
  { value: "embedded", label: "Embedded images", description: "Indexes the raster images stored in each PDF. Few requests, but vector diagrams and plots are missed." },
  {
    value: "pages",
    label: "Pages and images",
    description: "Also renders pages that have no extractable text or carry a figure caption. Recommended for datasheets; the most requests and storage.",
  },
];

export interface SettingsTabProps {
  kb: KnowledgeBaseDetail;
  mayEdit: boolean;
  /** The setting was saved: reload the knowledge base. */
  onSaved: () => void;
  onReextracted: () => void;
}

/**
 * The knowledge base's settings: which images of its PDFs are indexed (`pdf_images`) and "Re-extract
 * outdated documents", which applies the setting to documents already there. Images need an
 * image-capable embedding model (`image_capable`): without one both are off with the reason, except
 * that images can still be turned off.
 */
export function SettingsTab({ kb, mayEdit, onSaved, onReextracted }: SettingsTabProps) {
  const id = useId();
  const saved = pdfImagesOf(kb);
  const [mode, setMode] = useState<PdfImages>(saved);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [savedNote, setSavedNote] = useState(false);
  const [reextractOpen, setReextractOpen] = useState(false);
  const [reextractNote, setReextractNote] = useState<string | null>(null);

  useEffect(() => {
    setMode(saved);
  }, [kb.id, saved]);

  const capable = kb.image_capable !== false; // an older API does not say: it refuses the save itself
  const reason = !mayEdit
    ? "You do not have permission to change this knowledge base."
    : !capable
      ? `Images need an image-capable embedding model. '${kb.embedding_model}'${kb.pending_embedding_model ? ` or the reindex's '${kb.pending_embedding_model}'` : ""} is not listed in EAP_IMAGE_EMBEDDING_MODELS.`
      : null;
  const reasonId = reason ? `${id}-reason` : undefined;
  // Turning images off is allowed with any model.
  const optionDisabled = (value: PdfImages) => !mayEdit || saving || (!capable && (saved === "off" || (value !== "off" && value !== saved)));
  const canSave = mayEdit && !saving && mode !== saved && (capable || mode === "off");

  const save = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!canSave) return;
    setSaving(true);
    setError(null);
    setSavedNote(false);
    try {
      await updateKnowledgeBase(kb.id, { pdf_images: mode });
      setSavedNote(true);
      onSaved();
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "The setting could not be saved");
    } finally {
      setSaving(false);
    }
  };

  return (
    <section aria-labelledby={`${id}-title`} className="flex min-w-0 max-w-3xl flex-col gap-4" data-testid="knowledge-settings">
      <h2 id={`${id}-title`} className="text-title text-foreground">Images in PDFs</h2>
      {reason ? <p id={reasonId} className={noticeClass} data-testid="knowledge-images-unavailable">{reason}</p> : null}
      <form onSubmit={(event) => void save(event)} className="flex min-w-0 flex-col gap-3">
        <fieldset className="flex min-w-0 flex-col gap-2" aria-describedby={reasonId}>
          <legend className="sr-only">Images to index from PDFs</legend>
          {MODES.map((option) => (
            <div key={option.value} className="flex min-w-0 items-start gap-2 rounded-md border border-border bg-surface p-3">
              <input
                type="radio"
                id={`${id}-${option.value}`}
                name={`${id}-pdf-images`}
                value={option.value}
                checked={mode === option.value}
                disabled={optionDisabled(option.value)}
                onChange={() => {
                  setMode(option.value);
                  setSavedNote(false);
                  setError(null);
                }}
                aria-describedby={`${id}-${option.value}-hint`}
                className="mt-1 size-4 shrink-0 accent-primary"
              />
              <div className="min-w-0">
                <label htmlFor={`${id}-${option.value}`} className="block text-label font-medium text-foreground">{option.label}</label>
                <p id={`${id}-${option.value}-hint`} className={hintClass}>{option.description}</p>
              </div>
            </div>
          ))}
        </fieldset>
        <div className="flex min-w-0 flex-col gap-1 text-label text-foreground" data-testid="knowledge-images-cost">
          <p>
            Cost: each image is one embedding request to this knowledge base&apos;s model, and its bytes are stored. In a sample of eight
            datasheets, pages mode took about 17 images and 3.6 MB per document. Estimate your documents first, on a worker:
          </p>
          <code className="block min-w-0 break-all rounded-md border border-border bg-muted/40 p-2 font-mono text-caption">
            python -m eap_worker.kb_image_estimate --tenant {kb.tenant_id} --knowledge-base {kb.id} --mode {mode === "embedded" ? "embedded" : "pages"}
          </code>
          <p>
            <a href={IMAGE_DOCS_URL} target="_blank" rel="noreferrer" className="text-info-text underline">How to estimate the cost (docs)</a>
          </p>
        </div>
        {error ? <p role="alert" className={alertClass} data-testid="knowledge-images-error">{error}</p> : null}
        {savedNote ? (
          <p role="status" className={noticeClass} data-testid="knowledge-images-saved">
            {saved === "off"
              ? "Saved. No more images are extracted; images already indexed stay until their documents are re-extracted."
              : "Saved. New and changed documents use this setting. To add images to documents already here, re-extract the outdated documents."}
          </p>
        ) : null}
        <div>
          <Button type="submit" variant="primary" disabled={!canSave} aria-describedby={reasonId} data-testid="knowledge-images-save">
            {saving ? "Saving…" : "Save"}
          </Button>
        </div>
      </form>
      <div className="flex min-w-0 flex-col items-start gap-2 border-t border-border pt-4">
        <p className={hintClass}>Applies the current setting to documents already here: each outdated document gets a new version and its own ingest run.</p>
        <Button
          variant="secondary"
          onClick={() => setReextractOpen(true)}
          disabled={!mayEdit || !capable}
          aria-describedby={reasonId}
          data-testid="knowledge-settings-reextract"
        >
          Re-extract outdated documents
        </Button>
        {reextractNote ? <p role="status" className={noticeClass} data-testid="knowledge-settings-reextract-note">{reextractNote}</p> : null}
      </div>
      {reextractOpen ? (
        <ReextractDialog
          kbId={kb.id}
          chunkerVersion={chunkerVersionOf(kb)}
          onClose={() => setReextractOpen(false)}
          onStarted={(result) => {
            setReextractOpen(false);
            setReextractNote(reextractStartedText(result));
            onReextracted();
          }}
        />
      ) : null}
    </section>
  );
}
