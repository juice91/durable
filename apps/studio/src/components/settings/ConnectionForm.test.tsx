import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  createConnection: vi.fn(),
  updateConnection: vi.fn(),
  testConnection: vi.fn(),
  listSecrets: vi.fn(),
  putSecret: vi.fn(),
  listAdapters: vi.fn(),
}));
vi.mock("@/lib/connections", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  createConnection: mocks.createConnection,
  updateConnection: mocks.updateConnection,
  testConnection: mocks.testConnection,
}));
vi.mock("@/lib/secrets", async (importOriginal) => ({ ...(await importOriginal<object>()), listSecrets: mocks.listSecrets, putSecret: mocks.putSecret }));
vi.mock("@/lib/kbSources", async (importOriginal) => ({ ...(await importOriginal<object>()), listAdapters: mocks.listAdapters }));

import { ApiError, ConflictError } from "@/lib/api";
import { ConnectionError, type Connection, type ServiceInfo } from "@/lib/connections";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import { findSelectOption, getSelectOption } from "@/test/select";
import { ConnectionForm } from "./ConnectionForm";

const T = "2026-11-18T10:00:00Z";
const FAKE = "fake-hubspot-token-value-0001";

export const SERVICES: ServiceInfo[] = [
  { id: "github", title: "GitHub", kind: "api_token", base_url: "https://api.github.com", own_base_url: true, fields: [{ key: "token", title: "Access token", required: false, help: "https://github.com/settings/tokens" }], settings: [], usable_in_steps: true },
  { id: "acme_catalog", title: "Acme Semiconductor", kind: "oauth2_client_credentials", base_url: "https://transact.example.com", own_base_url: true, fields: [{ key: "client_id", title: "Client ID", required: true, help: null }, { key: "client_secret", title: "Client secret", required: true, help: null }], settings: ["token_url"], usable_in_steps: false },
  { id: "custom", title: "Custom service", kind: null, base_url: null, own_base_url: true, fields: [], settings: [], usable_in_steps: true },
];

const connection = (over: Partial<Connection> = {}): Connection => ({
  id: "c1", name: "crm", kind: "api_token", service: "custom", base_url: "https://api.hubapi.com", config: { provider: "custom", allowed_hosts: ["api.hubapi.com"] },
  credential_refs: { token: "secret:crm-token" }, enabled: true, last_used_at: null, last_checked_at: null, last_status: null, last_error_code: null,
  created_at: T, updated_at: T, ...over,
});

const onClose = vi.fn();
const onSaved = vi.fn();

beforeEach(() => {
  mocks.createConnection.mockReset().mockResolvedValue(connection({ id: "c2" }));
  mocks.updateConnection.mockReset().mockResolvedValue(connection());
  mocks.testConnection.mockReset().mockResolvedValue({ ok: true, status: 200, error_code: null });
  mocks.listSecrets.mockReset().mockResolvedValue([]);
  mocks.putSecret.mockReset().mockResolvedValue({ restarted: [] });
  mocks.listAdapters.mockReset().mockResolvedValue([]);
  onClose.mockReset();
  onSaved.mockReset();
});
afterEach(() => cleanup());

function open(props: { editing?: Connection | null; connections?: Connection[] } = {}) {
  return render(<ConnectionForm editing={props.editing ?? null} services={SERVICES} connections={props.connections ?? []} onClose={onClose} onSaved={onSaved} />);
}
const type = (label: string, value: string, scope: HTMLElement = screen.getByRole("dialog")) => fireEvent.change(within(scope).getByLabelText(label), { target: { value } });
const group = (name: string) => screen.getByRole("group", { name: new RegExp(`^${name}`) });
const add = () => screen.getByRole("button", { name: "Add connection" });

async function fillHubspot() {
  open();
  type("Name", "crm");
  type("Base URL", "https://api.hubapi.com");
  type("Value", FAKE, group("Token"));
}

describe("setting a service up in one place", () => {
  it("tests without storing, then stores the secret before the connection", async () => {
    await fillHubspot();
    expect(within(group("Token")).getByLabelText("Secret name")).toHaveValue("crm-token");
    expect(within(group("Token")).getByLabelText("Value")).toHaveAttribute("type", "password");

    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    expect(await screen.findByTestId("connection-test")).toHaveTextContent("Connection OK (HTTP 200).");
    expect(mocks.testConnection).toHaveBeenCalledWith({ service: "custom", kind: "api_token", base_url: "https://api.hubapi.com", config: {}, credential_refs: {}, values: { token: FAKE } });
    expect(mocks.putSecret).not.toHaveBeenCalled();
    expect(mocks.createConnection).not.toHaveBeenCalled();

    fireEvent.click(add());
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(mocks.putSecret.mock.calls).toEqual([["crm-token", FAKE, undefined, { createOnly: true }]]);
    expect(mocks.createConnection).toHaveBeenCalledWith({
      name: "crm", service: "custom", kind: "api_token", base_url: "https://api.hubapi.com", config: {}, credential_refs: { token: "secret:crm-token" }, enabled: true,
    });
    expect(mocks.putSecret.mock.invocationCallOrder[0]).toBeLessThan(mocks.createConnection.mock.invocationCallOrder[0]);
    expect(document.body.innerHTML).not.toContain(FAKE);
    expect(onClose).toHaveBeenCalled();
  });

  it("says a failed test in words with the HTTP status, and forgets the answer on a change", async () => {
    mocks.testConnection.mockResolvedValue({ ok: false, status: 404, error_code: "connection_test_failed" });
    await fillHubspot();
    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    expect(await screen.findByTestId("connection-test")).toHaveTextContent("The service answered with an error (HTTP 404).");
    type("Test path (optional)", "/me");
    expect(screen.queryByTestId("connection-test")).toBeNull();
  });

  it("switches to the stored secret when the connection fails, and does not store it twice", async () => {
    mocks.createConnection.mockRejectedValueOnce(new ConnectionError(409, "connection_name_conflict", "A connection with this name already exists."));
    mocks.listSecrets.mockResolvedValueOnce([]).mockResolvedValue([{ name: "crm-token", created_at: T, updated_at: T }]);
    await fillHubspot();
    fireEvent.click(add());
    expect(await screen.findByTestId("connection-form-error")).toHaveTextContent("A connection with this name already exists.");
    const token = group("Token");
    expect(within(token).getByRole("radio", { name: "Use a stored secret" })).toBeChecked();
    expect(within(token).getByLabelText("Stored secret")).toHaveAttribute("data-value", "crm-token");
    expect(within(token).queryByLabelText("Value")).toBeNull();
    expect(document.body.innerHTML).not.toContain(FAKE);
    fireEvent.click(add());
    await waitFor(() => expect(mocks.createConnection).toHaveBeenCalledTimes(2));
    expect(mocks.putSecret).toHaveBeenCalledTimes(1);
  });

  it("stores each of two credentials once when saving is retried", async () => {
    mocks.putSecret.mockResolvedValueOnce({ restarted: [] }).mockRejectedValueOnce(new ApiError(500, "The secret could not be saved (HTTP 500); try again."));
    open();
    fireEvent.change(screen.getByLabelText("Service"), { target: { value: "acme_catalog" } });
    type("Name", "ti");
    type("Value", "fake-id-0001", group("Client ID"));
    type("Value", "fake-secret-0001", group("Client secret"));
    fireEvent.click(add());
    expect(await screen.findByTestId("connection-form-error")).toHaveTextContent("HTTP 500");
    fireEvent.click(add());
    await waitFor(() => expect(mocks.createConnection).toHaveBeenCalled());
    expect(mocks.putSecret.mock.calls.map((call) => call[0])).toEqual(["ti-client-id", "ti-client-secret", "ti-client-secret"]);
    expect(mocks.createConnection.mock.calls[0][0].credential_refs).toEqual({ client_id: "secret:ti-client-id", client_secret: "secret:ti-client-secret" });
  });

  it("says the secret name is taken and overwrites nothing", async () => {
    mocks.putSecret.mockRejectedValue(Object.assign(new ApiError(409, "A secret with that name already exists."), { apiCode: "secret_name_taken" }));
    mocks.listSecrets.mockResolvedValueOnce([]).mockResolvedValue([{ name: "crm-token", created_at: T, updated_at: T }]);
    await fillHubspot();
    fireEvent.click(add());
    expect(await within(group("Token")).findByRole("alert")).toHaveTextContent("A secret named crm-token already exists.");
    expect(mocks.createConnection).not.toHaveBeenCalled();
    expect(add()).toBeDisabled();
  });

  it("offers any stored secret but an OAuth client's, and shows who else uses it", async () => {
    mocks.listSecrets.mockResolvedValue([
      { name: "shared", created_at: T, updated_at: T, usages: [{ kind: "workflow", id: "w1", name: "Sync CRM", archived: false }] },
      { name: "google-client", created_at: T, updated_at: T, usages: [{ kind: "oauth_client", id: "google", name: "google", archived: false }] },
    ]);
    open();
    const token = group("Token");
    fireEvent.click(within(token).getByRole("radio", { name: "Use a stored secret" }));
    await findSelectOption("shared");
    expect(getSelectOption("google-client", token)).toBeUndefined();
    fireEvent.change(within(token).getByLabelText("Stored secret"), { target: { value: "shared" } });
    expect(token).toHaveTextContent("Also used by workflow Sync CRM.");
    expect(within(token).queryByRole("alert")).toBeNull();
  });

  it("clears the prefix for a header other than Authorization unless one was typed", () => {
    open();
    const prefix = () => screen.getByLabelText("Text before the key");
    expect(prefix()).toHaveValue("Bearer ");
    type("Header name", "X-API-Key");
    expect(prefix()).toHaveValue("");
    type("Header name", "Authorization");
    expect(prefix()).toHaveValue("Bearer ");
    type("Text before the key", "Token ");
    type("Header name", "X-API-Key");
    expect(prefix()).toHaveValue("Token ");
  });

  it("sends a key in a header of its own", async () => {
    await fillHubspot();
    type("Header name", "X-API-Key");
    fireEvent.click(add());
    await waitFor(() => expect(mocks.createConnection).toHaveBeenCalled());
    expect(mocks.createConnection.mock.calls[0][0].config).toEqual({ auth: { name: "X-API-Key" } });
  });

  it("shows only what the chosen sign-in needs", () => {
    open();
    expect(screen.getByLabelText("Where the key goes")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Sign-in"), { target: { value: "basic" } });
    expect(screen.queryByLabelText("Where the key goes")).toBeNull();
    expect(screen.getByLabelText("User name")).toBeInTheDocument();
    expect(group("Password")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Sign-in"), { target: { value: "none" } });
    expect(screen.queryByRole("group")).toBeNull();
    expect(screen.queryByLabelText("User name")).toBeNull();
  });

  it("asks nothing more of GitHub than its token, which is optional", async () => {
    open();
    fireEvent.change(screen.getByLabelText("Service"), { target: { value: "github" } });
    expect(screen.getByLabelText("Base URL")).toHaveValue("https://api.github.com");
    expect(screen.queryByLabelText("Sign-in")).toBeNull();
    expect(screen.queryByLabelText("Where the key goes")).toBeNull();
    type("Name", "repos");
    fireEvent.click(add());
    await waitFor(() => expect(mocks.createConnection).toHaveBeenCalled());
    expect(mocks.createConnection.mock.calls[0][0]).toMatchObject({ service: "github", kind: "api_token", config: {}, credential_refs: {} });
    expect(mocks.putSecret).not.toHaveBeenCalled();
  });

  it("warns about a second connection to the same service and host, and lets it be saved", async () => {
    open({ connections: [connection()] });
    type("Name", "crm2");
    type("Base URL", "https://api.hubapi.com/v2");
    type("Value", FAKE, group("Token"));
    expect(screen.getByTestId("connection-duplicate")).toHaveTextContent("crm already connects to api.hubapi.com.");
    expect(add()).toBeEnabled();
  });

  it("forgets what was typed when it is closed", () => {
    const view = open();
    type("Value", FAKE, group("Token"));
    view.unmount();
    open();
    expect(within(group("Token")).getByLabelText("Value")).toHaveValue("");
    expect(document.body.innerHTML).not.toContain(FAKE);
  });

  it("has no axe violations", async () => {
    await fillHubspot();
    await expectNoAxeViolations(document.body);
  }, AXE_TIMEOUT_MS);
});

describe("editing a connection", () => {
  const shared = [
    { name: "crm-token", created_at: T, updated_at: T, usages: [{ kind: "connection", id: "c1", name: "crm", archived: false }, { kind: "connection", id: "c3", name: "crm-eu", archived: false }] },
  ];
  const save = () => screen.getByRole("button", { name: "Save changes" });

  it("sends nothing for a save without a change", async () => {
    open({ editing: connection() });
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(mocks.updateConnection).not.toHaveBeenCalled();
    expect(mocks.putSecret).not.toHaveBeenCalled();
  });

  it("keeps the service fixed and sends only what changed", async () => {
    open({ editing: connection() });
    expect(screen.getByLabelText("Service")).toBeDisabled();
    expect(screen.getByLabelText("Sign-in")).toBeDisabled();
    type("Name", "crm-renamed");
    fireEvent.click(save());
    await waitFor(() => expect(mocks.updateConnection).toHaveBeenCalledWith("c1", { name: "crm-renamed" }));
  });

  it("keeps the config keys it does not change", async () => {
    open({ editing: connection() });
    type("Test path (optional)", "/me");
    fireEvent.click(save());
    await waitFor(() => expect(mocks.updateConnection).toHaveBeenCalled());
    expect(mocks.updateConnection.mock.calls[0][1]).toEqual({ config: { provider: "custom", allowed_hosts: ["api.hubapi.com"], test: { method: "GET", path: "/me" } } });
  });

  it("opens and saves a connection of a service the server no longer lists", async () => {
    open({ editing: connection({ service: "legacy", config: { provider: "legacy" } }) });
    type("Name", "old");
    fireEvent.click(save());
    await waitFor(() => expect(mocks.updateConnection).toHaveBeenCalledWith("c1", { name: "old" }));
  });

  it("names the other connections on the secret and replaces its value in one place", async () => {
    mocks.listSecrets.mockResolvedValue(shared);
    open({ editing: connection() });
    const token = group("Token");
    await waitFor(() => expect(token).toHaveTextContent("Also used by connection crm-eu."));
    fireEvent.click(within(token).getByRole("button", { name: "Replace value" }));
    const sheet = await screen.findByTestId("secret-sheet");
    fireEvent.change(within(sheet).getByLabelText("Secret value"), { target: { value: FAKE } });
    fireEvent.click(within(sheet).getByRole("button", { name: "Replace value" }));
    await waitFor(() => expect(mocks.putSecret).toHaveBeenCalledWith("crm-token", FAKE));
    await waitFor(() => expect(screen.queryByTestId("secret-sheet")).toBeNull());
    expect(document.body.innerHTML).not.toContain(FAKE);
  });

  it("shows the conflict notice on a 412", async () => {
    mocks.updateConnection.mockRejectedValue(new ConflictError("changed", 4, connection({ name: "theirs" })));
    open({ editing: connection() });
    type("Name", "mine");
    fireEvent.click(save());
    expect(await screen.findByTestId("conflict-notice")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("conflict-reload"));
    expect(screen.getByLabelText("Name")).toHaveValue("theirs");
  });

  it("names and links what uses the connection when a rename is refused", async () => {
    mocks.updateConnection.mockRejectedValue(new ConnectionError(409, "connection_in_use", "The connection is in use.", [{ kind: "workflow", id: "w1", name: "Sync CRM" }]));
    open({ editing: connection() });
    type("Name", "other");
    fireEvent.click(save());
    const alert = await screen.findByTestId("connection-form-error");
    expect(within(alert).getByRole("link", { name: "Sync CRM" })).toHaveAttribute("href", "/workflows/w1");
  });

  it("tests a mode a step cannot use only after saving", () => {
    open({ editing: connection({ service: "acme_catalog", kind: "oauth2_client_credentials", config: { provider: "acme_catalog" }, credential_refs: { client_id: "secret:a", client_secret: "secret:b" } }) });
    expect(screen.queryByRole("button", { name: "Test" })).toBeNull();
    expect(screen.getByText(/use Check in the list/)).toBeInTheDocument();
  });
});

describe("what will be sent", () => {
  const preview = () => screen.getByTestId("connection-key-preview").textContent;
  const note = () => screen.queryByTestId("connection-prefix-note");

  it("shows the header with its space, without the typed secret", async () => {
    await fillHubspot();
    expect(preview()).toBe("Sends Authorization: Bearer <key>");
    expect(preview()).not.toContain(FAKE);
    expect(note()).toBeNull();
  });

  it("shows a header of one's own", async () => {
    await fillHubspot();
    type("Header name", "X-API-Key");
    expect(preview()).toBe("Sends X-API-Key: <key>");
    expect(note()).toBeNull();
  });

  it("shows a query parameter", async () => {
    await fillHubspot();
    fireEvent.change(screen.getByRole("combobox", { name: "Where the key goes" }), { target: { value: "query" } });
    expect(preview()).toBe("Sends ?api_key=<key>");
    expect(preview()).not.toContain(FAKE);
  });

  it("says when a word has no space after it, and adds one only when asked", async () => {
    await fillHubspot();
    type("Text before the key", "Token");
    expect(preview()).toBe("Sends Authorization: Token<key>");
    expect(note()).toHaveTextContent("No space after “Token”.");

    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    await screen.findByTestId("connection-test");
    expect(mocks.testConnection.mock.calls[0][0].config).toEqual({ auth: { prefix: "Token" } });

    fireEvent.click(screen.getByRole("button", { name: "Add a space" }));
    expect(screen.getByLabelText("Text before the key")).toHaveValue("Token ");
    expect(preview()).toBe("Sends Authorization: Token <key>");
    expect(note()).toBeNull();
  });
});
