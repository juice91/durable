"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { ConflictNotice } from "@/components/shared/ConflictNotice";
import { Button } from "@/components/ui/Button";
import { Select } from "@/components/ui/Select";
import { Sheet, SheetBody, SheetContent, SheetFooter, SheetHeader } from "@/components/ui/Sheet";
import { toast } from "@/components/ui/Toaster";
import {
  blankForm,
  configFor,
  createBody,
  defaultPrefix,
  duplicateOf,
  editedConfig,
  formFor,
  isCustom,
  patchFor,
  serviceFor,
  credentialFields,
  type ConnectionFormState,
  type Credential,
} from "@/lib/connectionForm";
import {
  CUSTOM_SERVICE,
  ConnectionError,
  STEP_MODES,
  createConnection,
  resultText,
  testConnection,
  updateConnection,
  type Connection,
  type ConnectionUser,
  type ServiceField,
  type ServiceInfo,
  type TestResult,
} from "@/lib/connections";
import { listAdapters, providerInfo } from "@/lib/kbSources";
import { isNameTaken, listSecrets, putSecret, secretRef, type SecretInfo } from "@/lib/secrets";
import { useConflict } from "@/lib/useConflict";
import { ConnectionUsers, useSourceBases } from "./ConnectionUsers";
import { CredentialField } from "./CredentialField";
import { SecretSheet } from "./SecretSheet";

const inputClass = "w-full rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

const MODE_LABEL: [string, string][] = [
  ["api_token", "API key or token"],
  ["basic", "User name and password"],
  ["none", "No sign-in"],
];

const errorText = (reason: unknown, fallback: string): string => (reason instanceof Error && reason.message ? reason.message : fallback);

/** A secret name made from the connection's and the credential's. */
function suggestedName(connection: string, key: string, taken: Set<string>): string {
  const slug = connection.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
  if (!slug) return "";
  const base = `${/^[a-z]/.test(slug) ? slug : `conn-${slug}`}-${key.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`;
  let name = base;
  for (let n = 2; taken.has(name); n += 1) name = `${base}-${n}`;
  return name;
}

function Field({ id, label, hint, children }: { id: string; label: string; hint?: string; children: React.ReactNode }) {
  return (
    <div className="space-y-1">
      <label htmlFor={id} className="block text-sm font-medium text-foreground">
        {label}
      </label>
      {children}
      {hint ? <p className="text-caption text-muted-foreground">{hint}</p> : null}
    </div>
  );
}

/**
 * What the request will carry, spaces included (a field hides a trailing one). `<key>` stands for the key: the typed
 * value is never shown. A header word with nothing after it is pointed out, not changed: some services want it so.
 */
function KeyPreview({ place, name, prefix, onAddSpace }: { place: "header" | "query"; name: string; prefix: string; onAddSpace: () => void }) {
  if (!name) return null;
  const sent = place === "query" ? `?${name}=${prefix}<key>` : `${name}: ${prefix}<key>`;
  return (
    <div className="space-y-1 text-caption text-muted-foreground">
      <p data-testid="connection-key-preview">
        Sends <code className="whitespace-pre-wrap break-all font-mono text-foreground">{sent}</code>
      </p>
      {place === "header" && /^[A-Za-z0-9-]+$/.test(prefix) ? (
        <p className="flex flex-wrap items-center gap-2">
          <span data-testid="connection-prefix-note" className="text-warning-text">No space after “{prefix}”.</span>
          <Button type="button" variant="secondary" size="sm" onClick={onAddSpace}>
            Add a space
          </Button>
        </p>
      ) : null}
    </div>
  );
}

/**
 * Set a service up, or edit a connection, in one place: the service, how it signs in, and its secrets (stored ones or
 * new ones typed here). Test sends the unsaved form and stores nothing. Save stores new secrets first, then the
 * connection. Mounted only while open, so closing it drops whatever was typed.
 */
export function ConnectionForm({
  editing,
  services,
  connections,
  onClose,
  onSaved,
}: {
  editing: Connection | null;
  services: ServiceInfo[];
  /** The tenant's connections, for the duplicate warning. */
  connections: Connection[];
  onClose: () => void;
  onSaved: () => void;
}) {
  // What a save compares with; a 412 reload moves it to the current version.
  const [base, setBase] = useState(editing);
  const [form, setForm] = useState<ConnectionFormState>(() =>
    editing ? formFor(editing) : blankForm(services.find((item) => item.id === CUSTOM_SERVICE) ?? services[0]),
  );
  const [loadedSecrets, setSecrets] = useState<SecretInfo[]>([]);
  // Names known to exist that the loaded list may not show: stored here, or refused as taken.
  const [known, setKnown] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [result, setResult] = useState<TestResult | { error: string } | null>(null);
  const [error, setError] = useState<{ text: string; users: ConnectionUser[] } | null>(null);
  const [replacing, setReplacing] = useState<string | null>(null);
  const [tokenUrls, setTokenUrls] = useState<Record<string, string>>({});
  const testSeq = useRef(0);
  const sourceBases = useSourceBases(!!error?.users.some((user) => user.kind === "knowledge_source"));

  const finish = () => {
    toast.success(editing ? "Connection saved" : "Connection added");
    onSaved();
    onClose();
  };
  // 412: the connection changed elsewhere; Reload refills the form from their version, Overwrite saves on top of it.
  const conflict = useConflict<Connection>({ onSaved: finish });

  const refreshSecrets = useCallback(() => {
    listSecrets({ usages: true }).then(setSecrets, () => undefined);
  }, []);
  useEffect(refreshSecrets, [refreshSecrets]);
  useEffect(() => {
    if (editing) return;
    listAdapters().then(
      (adapters) =>
        setTokenUrls(Object.fromEntries(services.map((item) => [item.id, providerInfo(adapters, item.id)?.token_url ?? ""]))),
      () => undefined,
    );
  }, [editing, services]);

  const service = base ? serviceFor(services, base) : (services.find((item) => item.id === form.service) ?? services[0]);
  const unknown = !services.some((item) => item.id === service.id);
  const custom = isCustom(service);
  const config = base?.config ?? {};
  const fields = credentialFields(service, form.mode, base?.credential_refs ?? {});
  const stepMode = STEP_MODES.includes(form.mode);
  const showBaseUrl = service.own_base_url;
  const showAuth = form.mode === "api_token" && (custom || unknown || "auth" in config);
  const showUsername = form.mode === "basic" && (custom || unknown || service.settings.includes("username") || "auth" in config);
  const showTokenUrl = service.settings.includes("token_url") || "token_url" in config;
  const showHosts = "allowed_hosts" in config;
  const prefix = form.prefix ?? defaultPrefix(form.place, form.headerName);
  const showTestPath = stepMode && (custom || unknown || "test" in config);

  // Secrets of this connection are not "another user" of themselves.
  const secrets: SecretInfo[] = [
    ...loadedSecrets.map((secret) => (base && secret.usages ? { ...secret, usages: secret.usages.filter((use) => use.kind !== "connection" || use.id !== base.id) } : secret)),
    ...known.filter((name) => !loadedSecrets.some((secret) => secret.name === name)).map((name) => ({ name, created_at: "", updated_at: "" })),
  ];
  const takenNames = new Set(secrets.map((secret) => secret.name));

  const needed = (field: ServiceField): boolean => field.required && (!base || field.key in base.credential_refs);
  const credential = (field: ServiceField): Credential => {
    const set = form.credentials[field.key] ?? (!base && field.required ? { source: "new" as const, name: "", value: "" } : { source: "stored" as const, name: "" });
    // A name not typed yet follows the connection's.
    return set.source === "new" && !set.name ? { ...set, name: suggestedName(form.name.trim(), field.key, takenNames) } : set;
  };
  const credentials = Object.fromEntries(fields.map((field) => [field.key, credential(field)]));
  const effective: ConnectionFormState = { ...form, credentials };

  const update = (patch: Partial<ConnectionFormState>) => {
    testSeq.current += 1;
    setResult(null);
    setTesting(false);
    setForm((current) => ({ ...current, ...patch }));
  };
  const setCredential = (key: string, next: Credential) => {
    const shown = credentials[key];
    // The name as shown is not one the person typed: keep it following the connection's.
    const typed = next.source === "new" && shown.source === "new" && next.name === shown.name ? { ...next, name: form.credentials[key]?.source === "new" ? form.credentials[key].name : "" } : next;
    update({ credentials: { ...form.credentials, [key]: typed } });
  };

  const chooseService = (id: string) => {
    const next = services.find((item) => item.id === id);
    if (!next) return;
    update({ ...blankForm(next), name: form.name, tokenUrl: tokenUrls[next.id] ?? "" });
  };

  const address = showBaseUrl ? form.baseUrl.trim() : (service.base_url ?? "");
  const addressGiven = !showBaseUrl || address !== "" || (!!base && base.base_url === null);
  const headerGiven = !showAuth || form.headerName.trim() !== "";
  const given = (field: ServiceField): boolean => {
    const value = credentials[field.key];
    if (value.source === "new") return value.value !== "";
    return value.name !== "" || !needed(field);
  };
  const credentialsReady = fields.every((field) => {
    const value = credentials[field.key];
    return given(field) && (value.source === "stored" || (value.name.trim() !== "" && !takenNames.has(value.name.trim())));
  });
  const valid = form.name.trim() !== "" && addressGiven && headerGiven && credentialsReady;
  const testable = addressGiven && headerGiven && fields.every(given);
  const duplicate = duplicateOf(connections, service.id, address, base?.id ?? null);

  const test = async () => {
    const seq = ++testSeq.current;
    setTesting(true);
    setResult(null);
    const refs: Record<string, string> = {};
    const values: Record<string, string> = {};
    for (const [key, value] of Object.entries(credentials)) {
      if (value.source === "new") values[key] = value.value;
      else if (value.name) refs[key] = secretRef(value.name);
    }
    try {
      const answer = await testConnection({
        service: service.id,
        kind: form.mode,
        ...(showBaseUrl && address ? { base_url: address } : {}),
        config: base ? editedConfig(base, form) : configFor(form),
        credential_refs: refs,
        values,
      });
      if (seq === testSeq.current) setResult(answer);
    } catch (reason: unknown) {
      if (seq === testSeq.current) setResult({ error: errorText(reason, "The test could not run") });
    } finally {
      if (seq === testSeq.current) setTesting(false);
    }
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (busy || !valid) return;
    setBusy(true);
    setError(null);
    const stored = { ...credentials };
    try {
      for (const [key, value] of Object.entries(credentials)) {
        if (value.source !== "new") continue;
        const name = value.name.trim();
        try {
          // Only creates, so a secret made since the list was loaded is never replaced.
          await putSecret(name, value.value, undefined, { createOnly: true });
        } catch (reason: unknown) {
          if (isNameTaken(reason)) {
            setKnown((names) => [...names, name]);
            setForm((current) => ({ ...current, credentials: { ...current.credentials, [key]: { source: "new", name, value: "" } } }));
            refreshSecrets();
          } else {
            setError({ text: errorText(reason, "The secret could not be saved"), users: [] });
          }
          return;
        }
        // Stored: the field now names it, so saving again does not store it twice and the value is gone.
        stored[key] = { source: "stored", name };
        setKnown((names) => [...names, name]);
        setForm((current) => ({ ...current, credentials: { ...current.credentials, [key]: { source: "stored", name } } }));
      }
      const saving: ConnectionFormState = { ...effective, credentials: stored };
      if (base) {
        const patch = patchFor(base, saving);
        if (Object.keys(patch).length === 0) {
          onClose();
          return;
        }
        if ((await conflict.guard(() => updateConnection(base.id, patch))) === undefined) return; // held as a conflict notice
      } else {
        await createConnection(createBody(service, saving));
      }
      finish();
    } catch (reason: unknown) {
      setError({ text: errorText(reason, "The connection could not be saved"), users: reason instanceof ConnectionError ? reason.users : [] });
      refreshSecrets();
    } finally {
      setBusy(false);
    }
  };

  const reload = (current: Connection | undefined) => {
    if (!current) return;
    setBase(current);
    update(formFor(current));
  };

  return (
    <Sheet open onOpenChange={(next) => { if (!next && !busy) onClose(); }}>
      <SheetContent size="md" data-testid="connection-sheet">
        <SheetHeader title={base ? `Edit ${base.name}` : "Add connection"} description="The connection keeps the names of its secrets, never their values." />
        <form onSubmit={submit} className="flex min-h-0 min-w-0 flex-1 flex-col">
          <SheetBody className="flex flex-col gap-4">
            <Field id="connection-service" label="Service">
              <Select id="connection-service" value={service.id} onValueChange={chooseService} disabled={!!base} className="w-full">
                {(unknown ? [...services, service] : services).map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.title}
                  </option>
                ))}
              </Select>
            </Field>
            <Field id="connection-name" label="Name" hint={base ? undefined : "Workflow steps and agents use this name."}>
              <input id="connection-name" value={form.name} onChange={(e) => update({ name: e.target.value })} maxLength={100} autoComplete="off" className={inputClass} />
            </Field>
            {showBaseUrl ? (
              <Field id="connection-base-url" label="Base URL">
                <input id="connection-base-url" value={form.baseUrl} onChange={(e) => update({ baseUrl: e.target.value })} inputMode="url" autoComplete="off" spellCheck={false} placeholder="https://api.example.com" className={`${inputClass} font-mono`} />
              </Field>
            ) : null}
            {duplicate ? (
              <p role="status" data-testid="connection-duplicate" className="break-words text-label text-warning-text">
                {duplicate.name} already connects to {duplicate.host}.
              </p>
            ) : null}
            {custom ? (
              <Field id="connection-mode" label="Sign-in">
                <Select id="connection-mode" value={form.mode} onValueChange={(mode) => update({ mode })} disabled={!!base} className="w-full">
                  {MODE_LABEL.map(([value, label]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ))}
                </Select>
              </Field>
            ) : null}
            {showAuth ? (
              <>
                <Field id="connection-place" label="Where the key goes">
                  <Select
                    id="connection-place"
                    value={form.place}
                    onValueChange={(value) => {
                      const place = value === "query" ? "query" : "header";
                      // The usual name of each place, unless the person has their own.
                      const headerName = place === "query" && form.headerName === "Authorization" ? "api_key" : place === "header" && form.headerName === "api_key" ? "Authorization" : form.headerName;
                      update({ place, headerName });
                    }}
                    className="w-full"
                  >
                    <option value="header">In a header</option>
                    <option value="query">In the address (query parameter)</option>
                  </Select>
                </Field>
                <div className="grid gap-4 sm:grid-cols-2">
                  <Field id="connection-header" label={form.place === "query" ? "Parameter name" : "Header name"}>
                    <input id="connection-header" value={form.headerName} onChange={(e) => update({ headerName: e.target.value })} autoComplete="off" spellCheck={false} className={`${inputClass} font-mono`} />
                  </Field>
                  <Field id="connection-prefix" label="Text before the key">
                    <input id="connection-prefix" value={prefix} onChange={(e) => update({ prefix: e.target.value })} autoComplete="off" spellCheck={false} placeholder="None" className={`${inputClass} font-mono`} />
                  </Field>
                </div>
                <KeyPreview place={form.place} name={form.headerName.trim()} prefix={prefix} onAddSpace={() => update({ prefix: `${prefix} ` })} />
              </>
            ) : null}
            {showUsername ? (
              <Field id="connection-username" label="User name">
                <input id="connection-username" value={form.username} onChange={(e) => update({ username: e.target.value })} autoComplete="off" spellCheck={false} data-1p-ignore data-lpignore="true" className={inputClass} />
              </Field>
            ) : null}
            {showTokenUrl ? (
              <Field id="connection-token-url" label="Token URL">
                <input id="connection-token-url" value={form.tokenUrl} onChange={(e) => update({ tokenUrl: e.target.value })} inputMode="url" autoComplete="off" spellCheck={false} placeholder="The provider's default" className={`${inputClass} font-mono`} />
              </Field>
            ) : null}
            {fields.map((field) => (
              <CredentialField
                key={`${service.id}:${field.key}`}
                title={field.title}
                required={field.required}
                help={field.help}
                secrets={secrets}
                value={credentials[field.key]}
                onChange={(next) => setCredential(field.key, next)}
                onReplace={
                  base && credentials[field.key].source === "stored" && base.credential_refs[field.key] === secretRef((credentials[field.key] as { name: string }).name)
                    ? () => setReplacing((credentials[field.key] as { name: string }).name)
                    : undefined
                }
              />
            ))}
            {showHosts ? (
              <Field id="connection-hosts" label="Allowed hosts" hint="The key is sent to these hosts only. Separate them with commas.">
                <input id="connection-hosts" value={form.allowedHosts} onChange={(e) => update({ allowedHosts: e.target.value })} autoComplete="off" spellCheck={false} className={`${inputClass} font-mono`} />
              </Field>
            ) : null}
            {showTestPath ? (
              <Field id="connection-test-path" label="Test path (optional)" hint="A path that answers when the key works. Without one, Test asks for /.">
                <input id="connection-test-path" value={form.testPath} onChange={(e) => update({ testPath: e.target.value })} autoComplete="off" spellCheck={false} placeholder="/me" className={`${inputClass} font-mono`} />
              </Field>
            ) : null}
            {stepMode ? (
              <div className="flex min-w-0 flex-wrap items-center gap-3">
                <Button type="button" variant="secondary" size="sm" disabled={!testable || testing || busy} onClick={() => void test()}>
                  {testing ? "Testing…" : "Test"}
                </Button>
                {result ? (
                  <p role="status" data-testid="connection-test" className={`min-w-0 flex-1 break-words text-label ${"ok" in result && result.ok ? "text-success-text" : "text-destructive-text"}`}>
                    {"error" in result ? result.error : resultText(result)}
                  </p>
                ) : null}
              </div>
            ) : (
              <p className="text-caption text-muted-foreground">This sign-in is tested after saving: use Check in the list.</p>
            )}
            <ConflictNotice state={conflict} onReload={reload} />
            {error ? (
              <div role="alert" data-testid="connection-form-error" className="space-y-1 text-label text-destructive-text">
                <p>{error.text}</p>
                {error.users.length > 0 ? <ConnectionUsers users={error.users} sourceBases={sourceBases} label="Used by" /> : null}
              </div>
            ) : null}
          </SheetBody>
          <SheetFooter>
            <Button type="button" variant="ghost" onClick={onClose} disabled={busy}>
              Cancel
            </Button>
            <Button type="submit" variant="primary" disabled={busy || !valid}>
              {base ? "Save changes" : "Add connection"}
            </Button>
          </SheetFooter>
        </form>
      </SheetContent>
      {replacing ? (
        <SecretSheet
          replacing={replacing}
          secrets={loadedSecrets}
          onReplace={setReplacing}
          onClose={() => setReplacing(null)}
          onSaved={() => {
            setReplacing(null);
            toast.success("Secret saved");
            update({});
            refreshSecrets();
          }}
          onTaken={refreshSecrets}
        />
      ) : null}
    </Sheet>
  );
}
