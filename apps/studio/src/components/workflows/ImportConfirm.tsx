"use client";

/**
 * What a person confirms before creating the drafts: the literal secrets found in the file (each stored only when
 * ticked) and the e-mail addresses that became workflow inputs (an address is kept only as a ticked default). The
 * file's secret values never come to the browser: an empty masked input means "the value from the file". Tokens only.
 */
import React, { useId } from "react";
import { SECRET_NAME, type ImportPreview, type SecretDecision } from "@/lib/workflowImports";

const card = "min-w-0 space-y-3 rounded-md border border-border bg-card p-4";
const field = "w-full rounded-md border border-border bg-surface px-2 py-1 font-mono text-body text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60";
const check = "flex items-start gap-2 text-label text-foreground";

export type SecretDraft = SecretDecision & { save: boolean };

/** Why a ticked secret cannot be sent as it is, or null. */
export function secretProblem(draft: SecretDraft, taken: ReadonlySet<string>): string | null {
  if (!draft.save) return null;
  if (!SECRET_NAME.test(draft.name)) return "A secret name uses lowercase letters, digits, dots, dashes and underscores, and starts with a letter.";
  if (taken.has(draft.name) && !draft.reuse) return "A secret with this name already exists. Reuse it, or choose another name.";
  return null;
}

function SecretItem({ item, draft, taken, onChange }: {
  item: ImportPreview["secrets"][number];
  draft: SecretDraft;
  taken: ReadonlySet<string>;
  onChange: (draft: SecretDraft) => void;
}) {
  const id = useId();
  const exists = taken.has(draft.name);
  const problem = secretProblem(draft, taken);
  return (
    <fieldset className="min-w-0 space-y-2 rounded-md border border-border p-3">
      <legend className="break-words px-1 text-label font-semibold text-foreground">{item.node}: {item.field}</legend>
      <p className="text-caption text-muted-foreground">{item.hint}</p>
      <div className="grid min-w-0 gap-2 md:grid-cols-2">
        <div className="space-y-1">
          <label htmlFor={`${id}-name`} className="block text-label text-foreground">Secret name</label>
          <input id={`${id}-name`} value={draft.name} maxLength={64} autoComplete="off" data-1p-ignore data-lpignore="true" data-form-type="other" spellCheck={false}
            aria-invalid={problem ? true : undefined} aria-describedby={problem ? `${id}-problem` : undefined}
            onChange={(event) => onChange({ ...draft, name: event.target.value, reuse: false })} className={field} />
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-value`} className="block text-label text-foreground">Value</label>
          <input id={`${id}-value`} type="password" value={draft.reuse ? "" : draft.value ?? ""} maxLength={8192} disabled={draft.reuse}
            placeholder={draft.reuse ? "The stored value is kept" : "•••••••• from the file"} autoComplete="new-password" data-1p-ignore data-lpignore="true" data-form-type="other" spellCheck={false}
            onChange={(event) => onChange({ ...draft, value: event.target.value })} className={field} />
        </div>
      </div>
      <label className={check}>
        <input type="checkbox" checked={draft.save} onChange={(event) => onChange({ ...draft, save: event.target.checked })} />
        <span>Save as secret</span>
      </label>
      {draft.save && exists ? (
        <label className={check}>
          <input type="checkbox" checked={Boolean(draft.reuse)} onChange={(event) => onChange({ ...draft, reuse: event.target.checked, value: "" })} />
          <span>Reuse the stored value (it is not changed)</span>
        </label>
      ) : null}
      {problem ? <p id={`${id}-problem`} className="text-label text-destructive-text">{problem}</p> : null}
    </fieldset>
  );
}

export function ImportConfirm({ preview, drafts, taken, defaults, onSecret, onDefault }: {
  preview: ImportPreview;
  drafts: Record<string, SecretDraft>;
  taken: ReadonlySet<string>;
  defaults: ReadonlySet<string>;
  onSecret: (draft: SecretDraft) => void;
  onDefault: (key: string, chosen: boolean) => void;
}) {
  return (
    <>
      {preview.secrets.length > 0 ? (
        <section aria-label="Secrets found" className={card}>
          <h2 className="text-title font-semibold text-foreground">Secrets found in the file</h2>
          {preview.can_store_secrets ? (
            <>
              <p className="text-label text-muted-foreground">
                Tick the ones to store. Leave a value empty to use the one from the file; it is not shown. The others stay placeholders you fill in later.
              </p>
              {preview.secrets.map((item) => (
                <SecretItem key={item.key} item={item} draft={drafts[item.key]} taken={taken} onChange={onSecret} />
              ))}
            </>
          ) : (
            <p className="text-label text-foreground">
              You cannot store secrets here, so each stays a placeholder: an administrator stores them under Settings.
            </p>
          )}
        </section>
      ) : null}
      {preview.emails.length > 0 ? (
        <section aria-label="E-mail inputs" className={card}>
          <h2 className="text-title font-semibold text-foreground">E-mail addresses become inputs</h2>
          <p className="text-label text-muted-foreground">
            A run gives each input its address. Tick one to keep the file&apos;s address as that input&apos;s default; it is kept nowhere else.
          </p>
          {preview.emails.map((email) => (
            <label key={email.key} className={check}>
              <input type="checkbox" checked={defaults.has(email.key)} onChange={(event) => onDefault(email.key, event.target.checked)} />
              <span className="min-w-0 break-words">
                Use <span className="font-mono">{email.address}</span> as the default of <span className="font-mono">{email.input}</span> ({email.node}: {email.field})
              </span>
            </label>
          ))}
        </section>
      ) : null}
    </>
  );
}
