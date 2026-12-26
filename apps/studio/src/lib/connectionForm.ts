// The state of the connection form and what it sends. The rules of the `config` keys (auth, allowed_hosts, test) are
// eap_connections'; a key at its default is left out. Editing sends only what the person changed, and starts from the
// stored config, so a key the form has no field for is never lost.
import { CUSTOM_SERVICE, refName, type Connection, type ConnectionBody, type ConnectionPatch, type ServiceField, type ServiceInfo } from "./connections";
import { secretRef } from "./secrets";

export type Credential = { source: "stored"; name: string } | { source: "new"; name: string; value: string };

export interface ConnectionFormState {
  service: string;
  name: string;
  /** The auth mode. */
  mode: string;
  baseUrl: string;
  place: "header" | "query";
  headerName: string;
  /** null: the default for the place and name. */
  prefix: string | null;
  username: string;
  testPath: string;
  allowedHosts: string;
  tokenUrl: string;
  /** By credential key; a key that is absent has its field's default. */
  credentials: Record<string, Credential>;
}

const DEFAULT_HEADER = "Authorization";

export const defaultPrefix = (place: string, name: string): string => (place === "header" && name.trim().toLowerCase() === "authorization" ? "Bearer " : "");

const str = (value: unknown): string => (typeof value === "string" ? value : "");
const record = (value: unknown): Record<string, unknown> => (typeof value === "object" && value !== null && !Array.isArray(value) ? (value as Record<string, unknown>) : {});
const hosts = (text: string): string[] => text.split(/[\s,]+/).filter(Boolean);

export function blankForm(service: ServiceInfo): ConnectionFormState {
  return {
    service: service.id,
    name: "",
    mode: service.kind ?? "api_token",
    baseUrl: service.base_url ?? "",
    place: "header",
    headerName: DEFAULT_HEADER,
    prefix: null,
    username: "",
    testPath: "",
    allowedHosts: "",
    tokenUrl: "",
    credentials: {},
  };
}

export function formFor(connection: Connection): ConnectionFormState {
  const auth = record(connection.config.auth);
  const allowed = Array.isArray(connection.config.allowed_hosts) ? connection.config.allowed_hosts.filter((host) => typeof host === "string") : [];
  return {
    service: connection.service,
    name: connection.name,
    mode: connection.kind,
    baseUrl: connection.base_url ?? "",
    place: auth.in === "query" ? "query" : "header",
    headerName: typeof auth.name === "string" ? auth.name : DEFAULT_HEADER,
    prefix: typeof auth.prefix === "string" ? auth.prefix : null,
    username: str(auth.username),
    testPath: str(record(connection.config.test).path),
    allowedHosts: allowed.join(", "),
    tokenUrl: str(connection.config.token_url),
    credentials: Object.fromEntries(Object.entries(connection.credential_refs).map(([key, ref]) => [key, { source: "stored", name: refName(ref) }])),
  };
}

/** The row's service as the list describes it, or a stand-in for one the server no longer lists. */
export function serviceFor(services: readonly ServiceInfo[], connection: Connection): ServiceInfo {
  return (
    services.find((item) => item.id === connection.service) ?? {
      id: connection.service,
      title: connection.service,
      kind: connection.kind,
      base_url: connection.base_url,
      own_base_url: true,
      fields: [],
      settings: [],
      usable_in_steps: false,
    }
  );
}

const MODE_FIELDS: Record<string, [string, string][]> = {
  api_token: [["token", "Token"]],
  basic: [["password", "Password"]],
  oauth2_client_credentials: [["client_id", "Client ID"], ["client_secret", "Client secret"]],
};

/** The credentials a connection of this service and mode takes, plus any the row already holds. */
export function credentialFields(service: ServiceInfo, mode: string, refs: Record<string, string>): ServiceField[] {
  const fields = service.fields.length > 0 ? [...service.fields] : (MODE_FIELDS[mode] ?? []).map(([key, title]) => ({ key, title, required: true, help: null }));
  for (const key of Object.keys(refs)) {
    if (!fields.some((field) => field.key === key)) fields.push({ key, title: key, required: false, help: null });
  }
  return fields;
}

/** `auth` without its defaults, keeping keys this form does not know. */
function authFor(form: ConnectionFormState, stored: Record<string, unknown>): Record<string, unknown> {
  const auth = { ...stored };
  for (const key of ["in", "name", "prefix", "username"]) delete auth[key];
  if (form.mode === "api_token") {
    const name = form.headerName.trim();
    if (form.place !== "header") auth.in = form.place;
    if (name !== DEFAULT_HEADER) auth.name = name;
    if (form.prefix !== null && form.prefix !== defaultPrefix(form.place, name)) auth.prefix = form.prefix;
  }
  if (form.mode === "basic" && form.username) auth.username = form.username;
  return auth;
}

/** The stored config with what `form` changed from `initial` applied to it. */
function applyConfig(stored: Record<string, unknown>, initial: ConnectionFormState, form: ConnectionFormState): Record<string, unknown> {
  const config = { ...stored };
  const changed = (...keys: (keyof ConnectionFormState)[]) => keys.some((key) => initial[key] !== form[key]);
  const put = (key: string, value: unknown, empty: boolean) => {
    if (empty) delete config[key];
    else config[key] = value;
  };
  if (changed("mode", "place", "headerName", "prefix", "username")) {
    const auth = authFor(form, record(stored.auth));
    put("auth", auth, Object.keys(auth).length === 0);
  }
  if (changed("testPath")) {
    const path = form.testPath.trim();
    put("test", { method: str(record(stored.test).method) || "GET", path }, !path);
  }
  if (changed("allowedHosts")) put("allowed_hosts", hosts(form.allowedHosts), hosts(form.allowedHosts).length === 0);
  if (changed("tokenUrl")) put("token_url", form.tokenUrl.trim(), !form.tokenUrl.trim());
  return config;
}

/** What a form filled from nothing holds: each field at its default. */
const UNSET: Omit<ConnectionFormState, "service" | "name" | "mode" | "baseUrl" | "credentials"> = {
  place: "header",
  headerName: DEFAULT_HEADER,
  prefix: null,
  username: "",
  testPath: "",
  allowedHosts: "",
  tokenUrl: "",
};

/** The config of a new connection (or of a test of one): only what differs from the defaults. */
export function configFor(form: ConnectionFormState): Record<string, unknown> {
  // `mode` differs on purpose: auth is always worked out for a new connection.
  return applyConfig({}, { ...form, ...UNSET, mode: "" }, form);
}

/** The config an edit would leave, for a test of the unsaved form. */
export function editedConfig(connection: Connection, form: ConnectionFormState): Record<string, unknown> {
  return applyConfig(connection.config, formFor(connection), form);
}

/** `credential_refs` after the chosen stored secrets; a credential still typed (not stored) is not in it. */
export function refsFor(current: Record<string, string>, initial: ConnectionFormState["credentials"], credentials: ConnectionFormState["credentials"]): Record<string, string> {
  const refs = { ...current };
  for (const [key, credential] of Object.entries(credentials)) {
    const before = initial[key];
    if (credential.source !== "stored" || (before?.source === "stored" && before.name === credential.name)) continue;
    if (credential.name) refs[key] = secretRef(credential.name);
    else delete refs[key];
  }
  return refs;
}

const same = (a: unknown, b: unknown): boolean => {
  if (a === b) return true;
  if (typeof a !== "object" || typeof b !== "object" || a === null || b === null || Array.isArray(a) !== Array.isArray(b)) return false;
  const keys = Object.keys(a);
  return keys.length === Object.keys(b).length && keys.every((key) => key in b && same((a as Record<string, unknown>)[key], (b as Record<string, unknown>)[key]));
};

/** What a save of an edited connection sends: only what changed. */
export function patchFor(connection: Connection, form: ConnectionFormState): ConnectionPatch {
  const initial = formFor(connection);
  const patch: ConnectionPatch = {};
  const name = form.name.trim();
  if (name !== connection.name) patch.name = name;
  const baseUrl = form.baseUrl.trim();
  if (baseUrl && baseUrl !== initial.baseUrl) patch.base_url = baseUrl;
  const config = applyConfig(connection.config, initial, form);
  if (!same(config, connection.config)) patch.config = config;
  const refs = refsFor(connection.credential_refs, initial.credentials, form.credentials);
  if (!same(refs, connection.credential_refs)) patch.credential_refs = refs;
  return patch;
}

/** The body that creates a connection; every credential must already be a stored secret. */
export function createBody(service: ServiceInfo, form: ConnectionFormState): ConnectionBody {
  const body: ConnectionBody = {
    name: form.name.trim(),
    service: service.id,
    kind: form.mode,
    config: configFor(form),
    credential_refs: refsFor({}, {}, form.credentials),
    enabled: true,
  };
  if (service.own_base_url && form.baseUrl.trim()) body.base_url = form.baseUrl.trim();
  return body;
}

export function hostOf(url: string | null | undefined): string | null {
  try {
    return url ? new URL(url).host : null;
  } catch {
    return null;
  }
}

/** Another connection to the same service at the same host: a warning, never a block. */
export function duplicateOf(connections: readonly Connection[], service: string, baseUrl: string, ownId: string | null): { name: string; host: string } | null {
  const host = hostOf(baseUrl);
  if (!host) return null;
  const other = connections.find((item) => item.id !== ownId && item.service === service && hostOf(item.base_url) === host);
  return other ? { name: other.name, host } : null;
}

export const isCustom = (service: ServiceInfo): boolean => service.id === CUSTOM_SERVICE;
