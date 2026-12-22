"use client";

import React, { useId } from "react";
import { Button } from "@/components/ui/Button";
import { Select } from "@/components/ui/Select";
import type { Credential } from "@/lib/connectionForm";
import { usePermissions } from "@/lib/permissions";
import type { SecretInfo, SecretUsage } from "@/lib/secrets";

const inputClass = "w-full rounded-md border border-input bg-background px-3 py-2 font-mono text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";
/** Password managers must not fill or remember these fields. */
const NO_AUTOFILL = { "data-1p-ignore": true, "data-lpignore": "true", "data-form-type": "other", spellCheck: false } as const;

const USER_KIND: Record<SecretUsage["kind"], string> = {
  agent: "agent",
  workflow: "workflow",
  mcp_server: "MCP server",
  connection: "connection",
  webhook_trigger: "webhook trigger",
  oauth_client: "OAuth client",
};

/** Who else uses a secret: information only, any stored secret but an OAuth client's may be chosen. */
function otherUsers(secret: SecretInfo | undefined): string[] {
  if (secret?.usages) return secret.usages.filter((use) => !use.archived).map((use) => `${USER_KIND[use.kind]} ${use.name}`);
  return (secret?.used_by ?? []).map((server) => `MCP server ${server.name}`);
}

const isOAuthClients = (secret: SecretInfo): boolean => (secret.usages ?? []).some((use) => use.kind === "oauth_client");

function ReplaceButton({ name, onReplace }: { name: string; onReplace: () => void }) {
  const permissions = usePermissions("secret", name, ["edit"]);
  if (permissions.loading || !permissions.can("edit")) return null;
  return (
    <Button type="button" variant="secondary" size="sm" className="self-start" onClick={onReplace}>
      Replace value
    </Button>
  );
}

/**
 * One credential of a connection: a stored secret chosen by name, or a new one typed here (masked). The typed value
 * stays in the form's state; the form stores it when the person saves.
 */
export function CredentialField({
  title,
  required,
  help,
  secrets,
  value,
  onChange,
  onReplace,
}: {
  title: string;
  required: boolean;
  help: string | null;
  secrets: SecretInfo[];
  value: Credential;
  onChange: (next: Credential) => void;
  /** Offers Replace value for the chosen stored secret. */
  onReplace?: () => void;
}) {
  const id = useId();
  const chosen = value.source === "stored" ? value.name : "";
  const names = secrets.filter((secret) => !isOAuthClients(secret)).map((secret) => secret.name);
  const options = chosen && !names.includes(chosen) ? [chosen, ...names] : names;
  const users = otherUsers(secrets.find((secret) => secret.name === chosen));
  const taken = value.source === "new" && secrets.some((secret) => secret.name === value.name.trim());
  const radio = (source: Credential["source"], label: string) => (
    <label className="flex items-center gap-2 text-sm text-foreground">
      <input
        type="radio"
        name={`${id}-source`}
        checked={value.source === source}
        onChange={() => onChange(source === "stored" ? { source, name: "" } : { source, name: "", value: "" })}
      />
      {label}
    </label>
  );

  return (
    <fieldset className="flex min-w-0 flex-col gap-2 rounded-md border border-border p-3">
      <legend className="px-1 text-sm font-medium text-foreground">
        {title}
        {required ? null : <span className="font-normal text-muted-foreground"> (optional)</span>}
      </legend>
      <div className="flex flex-wrap gap-x-4 gap-y-1">
        {radio("stored", "Use a stored secret")}
        {radio("new", "New secret")}
      </div>
      {value.source === "stored" ? (
        <>
          <Select aria-label="Stored secret" value={value.name} onValueChange={(name) => onChange({ source: "stored", name })} className="w-full font-mono">
            <option value="">{required ? "Choose a stored secret…" : "None"}</option>
            {options.map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </Select>
          {users.length > 0 ? <p className="break-words text-caption text-muted-foreground">Also used by {users.join(", ")}.</p> : null}
          {value.name && onReplace ? <ReplaceButton name={value.name} onReplace={onReplace} /> : null}
        </>
      ) : (
        <>
          <div className="space-y-1">
            <label htmlFor={`${id}-name`} className="block text-caption font-medium text-foreground">
              Secret name
            </label>
            <input id={`${id}-name`} value={value.name} onChange={(e) => onChange({ ...value, name: e.target.value })} autoComplete="off" {...NO_AUTOFILL} className={inputClass} />
          </div>
          <div className="space-y-1">
            <label htmlFor={`${id}-value`} className="block text-caption font-medium text-foreground">
              Value
            </label>
            <input id={`${id}-value`} type="password" value={value.value} onChange={(e) => onChange({ ...value, value: e.target.value })} autoComplete="new-password" {...NO_AUTOFILL} className={inputClass} />
          </div>
          {taken ? (
            <p role="alert" className="break-words text-label text-destructive-text">
              A secret named {value.name.trim()} already exists. Choose it under Use a stored secret, or pick another name.
            </p>
          ) : null}
        </>
      )}
      {help ? (
        <p className="break-words text-caption text-muted-foreground">
          {help.startsWith("https://") ? (
            <a href={help} target="_blank" rel="noreferrer" className="underline underline-offset-4 hover:no-underline">
              Where to get it
            </a>
          ) : (
            help
          )}
        </p>
      ) : null}
    </fieldset>
  );
}
