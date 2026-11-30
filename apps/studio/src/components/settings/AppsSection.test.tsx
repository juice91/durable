import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  listApps: vi.fn(),
  listDirectory: vi.fn(),
  listProviderSetup: vi.fn(),
  addApp: vi.fn(),
  updateApp: vi.fn(),
  removeApp: vi.fn(),
  putOAuthClient: vi.fn(),
  listSecrets: vi.fn(),
  putSecret: vi.fn(),
  useCan: vi.fn(),
}));
vi.mock("@/lib/connectedAccounts", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  listApps: mocks.listApps, listDirectory: mocks.listDirectory, listProviderSetup: mocks.listProviderSetup,
  addApp: mocks.addApp, updateApp: mocks.updateApp, removeApp: mocks.removeApp, putOAuthClient: mocks.putOAuthClient,
}));
vi.mock("@/lib/secrets", async (importOriginal) => ({ ...(await importOriginal<object>()), listSecrets: mocks.listSecrets, putSecret: mocks.putSecret }));
vi.mock("@/lib/permissions", async (importOriginal) => ({ ...(await importOriginal<object>()), useCan: mocks.useCan }));

import { AppsSection } from "./AppsSection";
import { AccountsError } from "@/lib/connectedAccounts";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import { chooseValue } from "@/test/select";

const CAPABILITIES = [
  { id: "gmail.read", title: "Read mail", kind: "read" },
  { id: "gmail.draft", title: "Write drafts", kind: "private_write" },
];
const GMAIL = {
  slug: "gmail", title: "Gmail", summary: "Mail.", kind: "oauth", provider: "google", directory_id: "gmail", bot_access: "admin",
  enabled: true, revision: 1, capabilities: CAPABILITIES, configured: false,
};
const SETUP = { provider: "google", title: "Google", redirect_uri: "https://api.example.test/api/v1/oauth/callback", capabilities: CAPABILITIES, client: null };

beforeEach(() => {
  for (const mock of Object.values(mocks)) mock.mockReset();
  mocks.useCan.mockReturnValue(true);
  mocks.listApps.mockResolvedValue([GMAIL]);
  mocks.listDirectory.mockResolvedValue([
    { id: "gmail", title: "Gmail", summary: "Mail.", provider: "google", capabilities: CAPABILITIES },
    { id: "google-drive", title: "Google Drive", summary: "Files.", provider: "google", capabilities: [] },
  ]);
  mocks.listProviderSetup.mockResolvedValue([SETUP]);
  mocks.listSecrets.mockResolvedValue([{ name: "google-client", created_at: "2026-11-30T10:00:00Z", updated_at: "2026-11-30T10:00:00Z" }]);
  mocks.putOAuthClient.mockResolvedValue({ client_id: "c1", client_secret_ref: "secret:google-client", capabilities: [], broken_code: null, revision: 1 });
  mocks.addApp.mockResolvedValue({ ...GMAIL, slug: "google-drive", title: "Google Drive" });
  mocks.updateApp.mockResolvedValue({ ...GMAIL, enabled: false });
  mocks.removeApp.mockResolvedValue(undefined);
});
afterEach(() => cleanup());

async function shown() {
  render(<AppsSection />);
  await screen.findByText("https://api.example.test/api/v1/oauth/callback");
}

async function fillClient() {
  fireEvent.change(screen.getByLabelText("Client ID"), { target: { value: "c1" } });
  chooseValue(screen.getByLabelText("Client secret"), "google-client");
  fireEvent.click(screen.getByRole("button", { name: "Save Google setup" }));
}

describe("AppsSection", () => {
  it("shows the redirect address to register and saves the client with a stored secret's name", async () => {
    await shown();
    await fillClient();
    await waitFor(() => expect(mocks.putOAuthClient).toHaveBeenCalledWith("google", {
      client_id: "c1", secretName: "google-client", capabilities: ["gmail.read", "gmail.draft"], confirmNewClient: false,
    }));
  });

  it("asks before a new client id disconnects people", async () => {
    mocks.putOAuthClient.mockRejectedValueOnce(new AccountsError(409, "a new client id disconnects 2 connected account(s)", "client_change_confirm_required"));
    await shown();
    await fillClient();
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("2 connected account(s)");
    fireEvent.click(within(dialog).getByRole("button", { name: "Change the client" }));
    await waitFor(() => expect(mocks.putOAuthClient).toHaveBeenLastCalledWith("google", expect.objectContaining({ confirmNewClient: true })));
  });

  it("warns when the provider refused the client", async () => {
    mocks.listProviderSetup.mockResolvedValue([{ ...SETUP, client: { client_id: "c1", client_secret_ref: "secret:google-client", capabilities: ["gmail.read"], broken_code: "invalid_client", revision: 2 } }]);
    await shown();
    expect(screen.getByRole("alert")).toHaveTextContent("refused this client");
  });

  it("adds an app from the directory, turns one off and removes one after asking", async () => {
    await shown();
    fireEvent.click(screen.getByRole("button", { name: "Add Google Drive" }));
    await waitFor(() => expect(mocks.addApp).toHaveBeenCalledWith("google-drive"));
    expect(screen.queryByRole("button", { name: "Add Gmail" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Turn off Gmail" }));
    await waitFor(() => expect(mocks.updateApp).toHaveBeenCalledWith("gmail", { enabled: false }));
    fireEvent.click(screen.getByRole("button", { name: "Remove Gmail" }));
    const dialog = await screen.findByRole("dialog");
    expect(mocks.removeApp).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(mocks.removeApp).toHaveBeenCalledWith("gmail"));
  });

  it("offers a person who is no admin nothing to change and asks for no provider setup", async () => {
    mocks.useCan.mockReturnValue(false);
    render(<AppsSection />);
    await screen.findByText("Gmail");
    expect(screen.queryByRole("button", { name: /Add|Remove|Turn off|Save/ })).toBeNull();
    expect(mocks.listProviderSetup).not.toHaveBeenCalled();
  });

  it("has no accessibility violations", async () => {
    const view = render(<AppsSection />);
    await screen.findByText("https://api.example.test/api/v1/oauth/callback");
    await expectNoAxeViolations(view.container);
  }, AXE_TIMEOUT_MS);
});
