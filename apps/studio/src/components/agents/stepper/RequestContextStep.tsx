"use client";

import React from "react";
import { ContextFieldsEditor } from "../ContextFieldsEditor";
import { acceptsClientContext, placeholders, stepForErrorMessage, stepStatus } from "../specSections";
import type { EditorStepDefinition, StepProps } from "./types";
import { readableError } from "@/components/agents/readableError";

/** Step 4: the request context fields (values are set per run, in the chat's context popover), and
 * whether the agent also reads other page context an AG-UI client sends. */
export function RequestContextStep({ draft, spec, onChange, onSpecChange, errors, services }: StepProps) {
  return (
    <div className="space-y-4">
      <ContextFieldsEditor
        value={draft.contextFields}
        onChange={(contextFields) => onChange({ contextFields })}
        usedNames={placeholders(draft.instructions)}
        onInsertPlaceholder={services.insertPlaceholder}
        sectionError={errors.target?.kind === "context_fields" && errors.serverError ? readableError(errors.serverError) : null}
      />
      <div className="space-y-1 rounded-md border border-border p-4">
        <label className="inline-flex cursor-pointer items-center gap-2 text-sm font-medium text-foreground">
          <input
            id="accept-client-context"
            type="checkbox"
            className="size-4 accent-primary"
            aria-describedby="accept-client-context-hint"
            checked={acceptsClientContext(spec)}
            // Left out of the spec while off, so the spec hash of an agent that does not use it holds.
            onChange={(e) => onSpecChange({ accept_client_context: e.target.checked ? true : undefined })}
          />
          Accept page context
        </label>
        <p id="accept-client-context-hint" className="text-xs text-muted-foreground">
          AG-UI context entries that name no field above reach the model with each turn as page-provided reference data,
          not as instructions.
        </p>
      </div>
    </div>
  );
}

export const requestContextStep: EditorStepDefinition = {
  id: "request-context",
  label: "Request context",
  Component: RequestContextStep,
  status: (spec) => stepStatus("request-context", spec)!,
  ownsError: (message) => stepForErrorMessage(message) === "request-context",
};
