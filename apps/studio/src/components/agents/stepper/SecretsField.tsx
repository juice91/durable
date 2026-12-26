"use client";

/**
 * The agent's declared secrets (`spec.secrets`): the names of stored secrets it passes to its tools. Publishing grants
 * them (docs/secrets.md, "Secrets an agent declares"). Names only; a value is never read or shown.
 */
import React, { useCallback, useRef, useState } from "react";
import { X } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { SecretPicker } from "@/components/settings/SecretPicker";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import { useCan } from "@/lib/permissions";
import { listSecrets } from "@/lib/secrets";
import { useListWhen } from "../toolsPicker/useListWhen";
import { useShownOnce } from "./knowledgeMemoryFields";

/** The API's bound (eap_schemas `MAX_AGENT_SECRETS`). */
export const MAX_AGENT_SECRETS = 32;

export function SecretsField({ value, onChange }: { value: readonly string[]; onChange: (next: string[]) => void }) {
  const ref = useRef<HTMLElement>(null);
  const shown = useShownOnce(ref);
  const list = useListWhen(shown, listSecrets, "Failed to load secrets");
  const [created, setCreated] = useState<string[]>([]);
  const mayCreate = useCan("secret", null, "create");
  const chosen = new Set(value);
  const names = [...new Set([...(list.items ?? []).map((secret) => secret.name), ...created])].filter((name) => !chosen.has(name)).sort();
  const onCreated = useCallback((name: string) => setCreated((current) => [...current, name]), []);
  const full = value.length >= MAX_AGENT_SECRETS;

  return (
    <section ref={ref} aria-labelledby="agent-secrets-heading" data-testid="agent-secrets" className="min-w-0 space-y-3 rounded-md border border-border p-4">
      <div>
        <h3 id="agent-secrets-heading" className="text-label font-medium text-foreground">Secrets</h3>
        <p className="mt-1 text-caption text-muted-foreground">
          Stored secrets this agent passes to its tools. Publishing grants them; naming one only in the instructions gives no access.
        </p>
      </div>
      {value.length > 0 ? (
        <ul aria-label="Chosen secrets" className="flex flex-wrap gap-2">
          {value.map((name) => (
            <li key={name} className="flex min-w-0 items-center gap-1 rounded-md border border-border bg-muted py-0.5 pl-2 pr-0.5">
              <span className="min-w-0 break-all font-mono text-label">{name}</span>
              <Button type="button" variant="ghost" size="sm" aria-label={`Remove secret ${name}`} onClick={() => onChange(value.filter((other) => other !== name))}>
                <X aria-hidden="true" strokeWidth={ICON_STROKE_WIDTH} className="size-icon" />
              </Button>
            </li>
          ))}
        </ul>
      ) : null}
      {list.error ? <p role="alert" className="text-label text-destructive-text">{list.error}</p> : null}
      {full ? (
        <p className="text-caption text-muted-foreground">An agent declares at most {MAX_AGENT_SECRETS} secrets.</p>
      ) : (
        <SecretPicker
          label="Add a secret"
          names={names}
          value=""
          canCreate={mayCreate}
          onChange={(name) => {
            if (name && !chosen.has(name)) onChange([...value, name]);
          }}
          onCreated={onCreated}
        />
      )}
    </section>
  );
}
