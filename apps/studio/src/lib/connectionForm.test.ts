import { describe, expect, it } from "vitest";
import type { Connection, ServiceInfo } from "./connections";
import { blankForm, configFor, credentialFields, duplicateOf, formFor, patchFor, serviceFor } from "./connectionForm";

const T = "2026-11-18T10:00:00Z";
const row = (over: Partial<Connection>): Connection => ({
  id: "c1", name: "conn", kind: "api_token", service: "custom", base_url: "https://api.example.com", config: { provider: "custom" },
  credential_refs: { token: "secret:tok" }, enabled: true, last_checked_at: null, last_status: null, last_error_code: null,
  last_used_at: null, created_at: T, updated_at: T, ...over,
});

const GITHUB: ServiceInfo = {
  id: "github", title: "GitHub", kind: "api_token", base_url: "https://api.github.com", own_base_url: true,
  fields: [{ key: "token", title: "Access token", required: false, help: null }], settings: [], usable_in_steps: true,
};
const VENDOR: ServiceInfo = {
  id: "acme_catalog", title: "Acme Semiconductor", kind: "oauth2_client_credentials", base_url: "https://transact.example.com",
  own_base_url: true, fields: [{ key: "client_id", title: "Client ID", required: true, help: null }, { key: "client_secret", title: "Client secret", required: true, help: null }],
  settings: ["token_url"], usable_in_steps: false,
};
const CUSTOM: ServiceInfo = { id: "custom", title: "Custom service", kind: null, base_url: null, own_base_url: true, fields: [], settings: [], usable_in_steps: true };

// The two connections in production.
const GITHUB_ROW = row({ name: "github-docs", service: "github", base_url: "https://api.github.com", config: { provider: "github" } });
const VENDOR_ROW = row({
  name: "ti-prod", service: "acme_catalog", kind: "oauth2_client_credentials", base_url: "https://transact.example.com",
  config: { provider: "acme_catalog", allowed_hosts: ["transact.example.com", "files.example.com"] },
  credential_refs: { client_id: "secret:ti-id", client_secret: "secret:ti-secret" },
});

describe("editing keeps what it does not change", () => {
  it.each([["GitHub", GITHUB_ROW], ["Acme Semiconductor", VENDOR_ROW]])("an unchanged %s row patches nothing", (_, connection) => {
    expect(patchFor(connection, formFor(connection))).toEqual({});
  });

  it.each([["GitHub", GITHUB_ROW], ["Acme Semiconductor", VENDOR_ROW]])("renaming a %s row sends the name only", (_, connection) => {
    expect(patchFor(connection, { ...formFor(connection), name: "renamed" })).toEqual({ name: "renamed" });
  });

  it("keeps allowed_hosts when another setting changes", () => {
    const patch = patchFor(VENDOR_ROW, { ...formFor(VENDOR_ROW), tokenUrl: "https://auth.example.com/token" });
    expect(patch).toEqual({ config: { provider: "acme_catalog", allowed_hosts: ["transact.example.com", "files.example.com"], token_url: "https://auth.example.com/token" } });
  });

  it("keeps config keys it has no field for", () => {
    const connection = row({ config: { provider: "custom", unknown: 1, test: { method: "HEAD", path: "/a" } } });
    expect(patchFor(connection, { ...formFor(connection), testPath: "/b" })).toEqual({ config: { provider: "custom", unknown: 1, test: { method: "HEAD", path: "/b" } } });
  });

  it("leaves an explicit default in the row alone", () => {
    const connection = row({ config: { provider: "custom", auth: { in: "header", name: "Authorization" } } });
    expect(patchFor(connection, formFor(connection))).toEqual({});
  });

  it("sends only the changed reference", () => {
    const form = formFor(VENDOR_ROW);
    const patch = patchFor(VENDOR_ROW, { ...form, credentials: { ...form.credentials, client_secret: { source: "stored", name: "ti-secret-2" } } });
    expect(patch).toEqual({ credential_refs: { client_id: "secret:ti-id", client_secret: "secret:ti-secret-2" } });
  });

  it("removes an optional reference", () => {
    const form = formFor(GITHUB_ROW);
    expect(patchFor(GITHUB_ROW, { ...form, credentials: { token: { source: "stored", name: "" } } })).toEqual({ credential_refs: {} });
  });
});

describe("the config a new connection sends", () => {
  const custom = () => ({ ...blankForm(CUSTOM), baseUrl: "https://api.example.com" });

  it("leaves every default out", () => {
    expect(configFor(custom())).toEqual({});
  });

  it("names a header without a prefix", () => {
    expect(configFor({ ...custom(), headerName: "X-API-Key" })).toEqual({ auth: { name: "X-API-Key" } });
  });

  it("keeps a typed prefix, also an empty one on Authorization", () => {
    expect(configFor({ ...custom(), prefix: "" })).toEqual({ auth: { prefix: "" } });
    expect(configFor({ ...custom(), headerName: "X-Key", prefix: "Token " })).toEqual({ auth: { name: "X-Key", prefix: "Token " } });
    expect(configFor({ ...custom(), prefix: "Bearer " })).toEqual({});
  });

  it("puts a key in the query", () => {
    expect(configFor({ ...custom(), place: "query", headerName: "api_key" })).toEqual({ auth: { in: "query", name: "api_key" } });
  });

  it("sends a user name for basic and a test path", () => {
    expect(configFor({ ...custom(), mode: "basic", username: "svc", testPath: "/me" })).toEqual({ auth: { username: "svc" }, test: { method: "GET", path: "/me" } });
  });

  it("sends no auth for no sign-in", () => {
    expect(configFor({ ...custom(), mode: "none", headerName: "X-API-Key" })).toEqual({});
  });
});

describe("the fields a service and mode need", () => {
  it("names a custom service's credential in plain words", () => {
    expect(credentialFields(CUSTOM, "api_token", {}).map((f) => f.title)).toEqual(["Token"]);
    expect(credentialFields(CUSTOM, "basic", {}).map((f) => f.title)).toEqual(["Password"]);
    expect(credentialFields(CUSTOM, "none", {})).toEqual([]);
  });

  it("keeps an unknown service usable with what the row holds", () => {
    const unknown = serviceFor([CUSTOM], row({ service: "legacy", kind: "oauth2_client_credentials", credential_refs: { client_id: "secret:a", extra: "secret:b" } }));
    expect(unknown.title).toBe("legacy");
    expect(credentialFields(unknown, "oauth2_client_credentials", { client_id: "secret:a", extra: "secret:b" }).map((f) => f.key)).toEqual(["client_id", "client_secret", "extra"]);
  });

  it("finds a definition by the row's service", () => {
    expect(serviceFor([GITHUB, VENDOR], VENDOR_ROW).id).toBe("acme_catalog");
  });
});

describe("the duplicate warning", () => {
  const rows = [row({ id: "a", name: "crm", base_url: "https://api.hubapi.com/v1" })];

  it("compares service and host", () => {
    expect(duplicateOf(rows, "custom", "https://api.hubapi.com", null)).toEqual({ name: "crm", host: "api.hubapi.com" });
    expect(duplicateOf(rows, "github", "https://api.hubapi.com", null)).toBeNull();
    expect(duplicateOf(rows, "custom", "https://api.example.com", null)).toBeNull();
    expect(duplicateOf(rows, "custom", "not a url", null)).toBeNull();
  });

  it("does not warn about the connection itself", () => {
    expect(duplicateOf(rows, "custom", "https://api.hubapi.com", "a")).toBeNull();
  });
});
