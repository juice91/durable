"use client";

import React, { forwardRef, useCallback, useEffect, useId, useImperativeHandle, useRef, useState } from "react";
import { uploadCardFile, type OperationInputField } from "@/lib/approvals";
import { deleteAttachment, fileMediaType, formatBytes } from "@/lib/attachments";
import { listSecrets } from "@/lib/secrets";

// The fields an approver fills in on an operation card (design: "Studio operations as cards", phase 2). The model never
// supplies these. A credential is typed into an uncontrolled masked input and read from it at the moment of approval: its
// value is not in React state, the markup's `value` attribute, a query cache, a mutation's variables or browser storage.

const INPUT_CLASS =
  "w-full rounded-md border border-input bg-background p-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

// The same guard as the secrets form: a browser or password manager must not fill in the person's own sign-in (Chrome ignores
// autocomplete="off" on a password input, hence "new-password" there), and no field is named "password".
const NO_AUTOFILL = { "data-1p-ignore": "true", "data-lpignore": "true", "data-form-type": "other" } as const;

export interface OperationInputsStatus {
  /** Every required field is filled (and the typed name matches), and no upload is still running. */
  ready: boolean;
}

export interface OperationInputsHandle {
  /** The values to send with the approval, read now. Empty optional fields are left out. */
  collect: () => Record<string, string>;
  /** Empty the masked inputs (after the card was answered). */
  clear: () => void;
}

export interface OperationInputsProps {
  fields: OperationInputField[];
  /** The card's target name: what a `confirm_name` field must equal. */
  targetName: string;
  onChange: (status: OperationInputsStatus) => void;
}

type PickedFile = { state: "uploading"; name: string } | { state: "done"; name: string; id: string };

/** Why a file is not accepted by the field, or null. The size and type limits are the field's own. */
export function cardFileRefusal(file: Pick<File, "name" | "type" | "size">, field: Pick<OperationInputField, "accept" | "max_bytes">): string | null {
  if (field.accept.length > 0) {
    const type = fileMediaType(file);
    const extension = `.${file.name.split(".").pop()?.toLowerCase() ?? ""}`;
    const accepted = field.accept.some((entry) => {
      const wanted = entry.trim().toLowerCase();
      return wanted.startsWith(".") ? wanted === extension : wanted === type;
    });
    if (!accepted) return `${file.name} is not a file type this card accepts (${field.accept.join(", ")}).`;
  }
  if (file.size === 0) return `${file.name} is empty.`;
  if (field.max_bytes !== null && file.size > field.max_bytes) {
    return `${file.name} is too large (${formatBytes(file.size)}). The limit is ${formatBytes(field.max_bytes)}.`;
  }
  return null;
}

/** The API's rule for a typed name: Unicode-normalised (NFC), outer spaces ignored, case kept. */
const sameName = (typed: string, shown: string): boolean => typed.trim().normalize("NFC") === shown.trim().normalize("NFC");

/** The names of the tenant's stored secrets, for a pick. Names only: a value is never read. */
function useSecretNames(enabled: boolean): { names: string[] | null; failed: boolean } {
  const [state, setState] = useState<{ names: string[] | null; failed: boolean }>({ names: null, failed: false });
  useEffect(() => {
    if (!enabled) return;
    let current = true;
    listSecrets()
      .then((items) => current && setState({ names: items.map((item) => item.name).sort(), failed: false }))
      .catch(() => current && setState({ names: [], failed: true }));
    return () => {
      current = false;
    };
  }, [enabled]);
  return state;
}

export const OperationInputs = forwardRef<OperationInputsHandle, OperationInputsProps>(function OperationInputs(
  { fields, targetName, onChange },
  handle,
) {
  const prefix = useId();
  const secretInputs = useRef<Record<string, HTMLInputElement | null>>({});
  // Only whether a masked field has something in it; never what.
  const [filled, setFilled] = useState<Record<string, boolean>>({});
  const [values, setValues] = useState<Record<string, string>>({});
  const [files, setFiles] = useState<Record<string, PickedFile | undefined>>({});
  const [fileErrors, setFileErrors] = useState<Record<string, string | undefined>>({});
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    const inputs = secretInputs.current;
    return () => {
      mounted.current = false;
      for (const input of Object.values(inputs)) if (input) input.value = "";
    };
  }, []);

  const needsNames = fields.some((field) => field.kind === "choice" && field.source === "secrets");
  const secretNames = useSecretNames(needsNames);

  const ready = fields.every((field) => {
    const value = values[field.name] ?? "";
    switch (field.kind) {
      case "secret":
        return !field.required || filled[field.name] === true;
      case "confirm_name":
        return sameName(value, targetName);
      case "file":
        return files[field.name]?.state === "uploading" ? false : !field.required || files[field.name]?.state === "done";
      case "text":
        return (!field.required || value.trim() !== "") && (field.max_chars === null || value.length <= field.max_chars);
      default:
        return !field.required || value !== "";
    }
  });
  const report = useRef(onChange);
  report.current = onChange;
  useEffect(() => report.current({ ready }), [ready]);

  useImperativeHandle(
    handle,
    () => ({
      collect: () => {
        const out: Record<string, string> = {};
        for (const field of fields) {
          const value = field.kind === "secret" ? (secretInputs.current[field.name]?.value ?? "") : (values[field.name] ?? "");
          if (value !== "") out[field.name] = value;
        }
        return out;
      },
      clear: () => {
        for (const input of Object.values(secretInputs.current)) if (input) input.value = "";
        setFilled({});
      },
    }),
    [fields, values],
  );

  const setValue = useCallback((name: string, value: string) => setValues((prev) => ({ ...prev, [name]: value })), []);

  const pick = async (field: OperationInputField, file: File | undefined) => {
    if (!file) return;
    const previous = files[field.name];
    const refusal = cardFileRefusal(file, field);
    setFileErrors((prev) => ({ ...prev, [field.name]: refusal ?? undefined }));
    if (refusal) return;
    if (previous?.state === "done") void deleteAttachment(previous.id).catch(() => undefined);
    setValue(field.name, "");
    setFiles((prev) => ({ ...prev, [field.name]: { state: "uploading", name: file.name } }));
    try {
      const { id } = await uploadCardFile(file);
      if (!mounted.current) return;
      setFiles((prev) => ({ ...prev, [field.name]: { state: "done", name: file.name, id } }));
      setValue(field.name, id);
    } catch (reason: unknown) {
      if (!mounted.current) return;
      setFiles((prev) => ({ ...prev, [field.name]: undefined }));
      setFileErrors((prev) => ({
        ...prev,
        [field.name]: reason instanceof Error && reason.message ? reason.message : `${file.name} could not be uploaded; try again.`,
      }));
    }
  };

  if (fields.length === 0) return null;
  return (
    <section data-testid="operation-inputs" aria-label="What you supply" className="min-w-0 space-y-3 rounded-md border border-border bg-card p-3">
      <p className="text-caption font-medium text-muted-foreground">What you supply (the Bot never sees it)</p>
      {fields.map((field) => {
        const id = `${prefix}-${field.name}`;
        const note = `${id}-note`;
        const label = (
          <label htmlFor={id} className="block text-sm font-medium text-foreground">
            {field.label}
            {field.required || field.kind === "confirm_name" ? null : <span className="font-normal text-muted-foreground"> (optional)</span>}
          </label>
        );
        if (field.kind === "secret") {
          return (
            <div key={field.name} className="space-y-1" data-testid={`operation-input-${field.name}`}>
              {label}
              <input
                id={id}
                ref={(node) => {
                  secretInputs.current[field.name] = node;
                }}
                name={`secret-ref-${field.name}`}
                type="password"
                autoComplete="new-password"
                spellCheck={false}
                {...NO_AUTOFILL}
                aria-describedby={note}
                onChange={(event) => {
                  const has = event.currentTarget.value.length > 0;
                  setFilled((prev) => (prev[field.name] === has ? prev : { ...prev, [field.name]: has }));
                }}
                className={`${INPUT_CLASS} font-mono`}
              />
              <p id={note} className="text-xs text-muted-foreground">
                Stored encrypted and never shown again.
              </p>
            </div>
          );
        }
        if (field.kind === "confirm_name") {
          const typed = values[field.name] ?? "";
          const mismatch = typed.trim() !== "" && !sameName(typed, targetName);
          return (
            <div key={field.name} className="space-y-1" data-testid={`operation-input-${field.name}`}>
              {label}
              <input
                id={id}
                name={`secret-ref-${field.name}`}
                type="text"
                autoComplete="off"
                spellCheck={false}
                {...NO_AUTOFILL}
                value={typed}
                aria-invalid={mismatch}
                aria-describedby={note}
                onChange={(event) => setValue(field.name, event.target.value)}
                className={INPUT_CLASS}
              />
              <p id={note} className="break-words text-xs text-muted-foreground">
                Type <span className="font-mono">{targetName}</span> to confirm (capitals count).
              </p>
            </div>
          );
        }
        if (field.kind === "choice") {
          const fromSecrets = field.source === "secrets";
          const options = fromSecrets ? (secretNames.names ?? []) : field.choices;
          return (
            <div key={field.name} className="space-y-1" data-testid={`operation-input-${field.name}`}>
              {label}
              <select
                id={id}
                name={`secret-ref-${field.name}`}
                autoComplete="off"
                {...NO_AUTOFILL}
                value={values[field.name] ?? ""}
                aria-describedby={note}
                onChange={(event) => setValue(field.name, event.target.value)}
                className={INPUT_CLASS}
              >
                <option value="">{fromSecrets && secretNames.names === null ? "Loading…" : "Choose…"}</option>
                {options.map((option) => (
                  <option key={option} value={option}>
                    {option}
                  </option>
                ))}
              </select>
              <p id={note} className="text-xs text-muted-foreground">
                {fromSecrets
                  ? secretNames.failed
                    ? "The list of secrets could not be read; try again."
                    : "Only the secret's name is used; its value stays where it is."
                  : " "}
              </p>
            </div>
          );
        }
        if (field.kind === "file") {
          const picked = files[field.name];
          const error = fileErrors[field.name];
          return (
            <div key={field.name} className="space-y-1" data-testid={`operation-input-${field.name}`}>
              {label}
              <input
                id={id}
                type="file"
                accept={field.accept.join(",") || undefined}
                aria-describedby={note}
                aria-invalid={error ? true : undefined}
                onChange={(event) => {
                  const file = event.currentTarget.files?.[0];
                  void pick(field, file);
                  event.currentTarget.value = "";
                }}
                className="block w-full text-sm text-foreground"
              />
              <p id={note} className="break-words text-xs text-muted-foreground">
                {picked?.state === "uploading" ? `Uploading ${picked.name}…` : picked ? `Ready: ${picked.name}` : "No file chosen."}
                {field.max_bytes !== null ? ` Up to ${formatBytes(field.max_bytes)}.` : ""}
              </p>
              {error ? (
                <p role="alert" data-testid={`operation-input-error-${field.name}`} className="text-xs text-destructive-text">
                  {error}
                </p>
              ) : null}
            </div>
          );
        }
        return (
          <div key={field.name} className="space-y-1" data-testid={`operation-input-${field.name}`}>
            {label}
            <input
              id={id}
              name={`secret-ref-${field.name}`}
              type="text"
              autoComplete="off"
              {...NO_AUTOFILL}
              value={values[field.name] ?? ""}
              maxLength={field.max_chars ?? undefined}
              onChange={(event) => setValue(field.name, event.target.value)}
              className={INPUT_CLASS}
            />
          </div>
        );
      })}
    </section>
  );
});
