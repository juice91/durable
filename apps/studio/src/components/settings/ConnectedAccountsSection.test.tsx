import React, { StrictMode } from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  listApps: vi.fn(),
  listMyConnections: vi.fn(),
  connectApp: vi.fn(),
  completeConnect: vi.fn(),
  disconnectPreview: vi.fn(),
  disconnectApp: vi.fn(),
  disconnectAccount: vi.fn(),
  makeDefaultAccount: vi.fn(),
  checkAccount: vi.fn(),
  openProvider: vi.fn(),
}));
vi.mock("@/lib/connectedAccounts", async (importOriginal) => ({ ...(await importOriginal<object>()), ...mocks }));

import { ConnectedAccountsSection } from "./ConnectedAccountsSection";
import { AccountsError } from "@/lib/connectedAccounts";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";

const T = "2026-11-30T10:00:00Z";
const app = (slug: string, title: string, over: object = {}) => ({
  slug, title, summary: `${title} for your Bots.`, kind: "oauth", provider: "google", directory_id: slug, bot_access: "admin",
  enabled: true, revision: 1, capabilities: [{ id: "gmail.read", title: "Read mail", kind: "read" }], configured: true, ...over,
});
const account = (over: object = {}) => ({
  id: "acc1", address: "person@example.test", status: "active", is_default: true, capabilities: ["gmail.read"],
  connected_at: T, last_used_at: null, ...over,
});
const row = (title: string) => screen.getByText(title, { selector: "h3" }).closest("li") as HTMLElement;

beforeEach(() => {
  window.history.replaceState(null, "", "/settings?tab=connected-accounts");
  for (const mock of Object.values(mocks)) mock.mockReset();
  mocks.listApps.mockResolvedValue([app("gmail", "Gmail"), app("google-drive", "Google Drive", { configured: false })]);
  mocks.listMyConnections.mockResolvedValue([]);
  mocks.connectApp.mockResolvedValue({ flow_id: "f1", authorization_url: "https://provider.test/auth?x=1" });
  mocks.completeConnect.mockResolvedValue({ app: "gmail", account: account() });
});
afterEach(() => cleanup());

async function shown() {
  render(<ConnectedAccountsSection />);
  await screen.findByText("Gmail", { selector: "h3" });
}

describe("ConnectedAccountsSection", () => {
  it("shows one row per app with its status, and Connect only where the provider is set up", async () => {
    await shown();
    expect(screen.getByRole("region", { name: "Connected accounts" })).toBeInTheDocument();
    expect(within(row("Gmail")).getByText("Not connected")).toBeInTheDocument();
    expect(within(row("Google Drive")).getByText("Not set up")).toBeInTheDocument();
    expect(within(row("Google Drive")).queryByRole("button", { name: /Connect/ })).toBeNull();
  });

  it("starts a sign-in and leaves for the provider", async () => {
    await shown();
    fireEvent.click(screen.getByRole("button", { name: "Connect Gmail" }));
    await waitFor(() => expect(mocks.openProvider).toHaveBeenCalledWith("https://provider.test/auth?x=1"));
    expect(mocks.connectApp).toHaveBeenCalledWith("gmail", false);
  });

  it("says why a sign-in cannot start", async () => {
    mocks.connectApp.mockRejectedValue(new AccountsError(409, "An admin has not set up this provider yet.", "oauth_client_missing"));
    await shown();
    fireEvent.click(screen.getByRole("button", { name: "Connect Gmail" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("An admin has not set up this provider yet.");
    expect(mocks.openProvider).not.toHaveBeenCalled();
  });

  it("completes a returning sign-in exactly once and removes the ticket from the address", async () => {
    window.history.replaceState(null, "", "/settings?tab=connected-accounts#flow=f1&ticket=fake-ticket");
    render(<StrictMode><ConnectedAccountsSection /></StrictMode>);
    await waitFor(() => expect(screen.getByTestId("accounts-status")).toHaveTextContent("Gmail is connected."));
    expect(mocks.completeConnect).toHaveBeenCalledTimes(1);
    expect(mocks.completeConnect).toHaveBeenCalledWith("f1", "fake-ticket");
    expect(window.location.href).not.toContain("fake-ticket");
  });

  it("tells a person whose sign-in was refused or could not be confirmed", async () => {
    window.history.replaceState(null, "", "/settings?tab=connected-accounts&status=failed");
    await shown();
    expect(screen.getByRole("alert")).toHaveTextContent("The sign-in was not finished. Nothing was connected.");
    cleanup();
    mocks.completeConnect.mockRejectedValue(new AccountsError(404, "This sign-in was started by somebody else, or has ended. Connect again.", "flow_not_found"));
    window.history.replaceState(null, "", "/settings?tab=connected-accounts#flow=f1&ticket=fake-ticket");
    await shown();
    expect(await screen.findByRole("alert")).toHaveTextContent("started by somebody else");
  });

  it("lists accounts, offers Reconnect for a dead one, and changes the default", async () => {
    mocks.listMyConnections.mockResolvedValue([{ app: "gmail", title: "Gmail", accounts: [
      account({ status: "needs_reauth" }),
      account({ id: "acc2", address: "work@example.test", is_default: false }),
    ] }]);
    await shown();
    const gmail = row("Gmail");
    expect(within(gmail).getByText("person@example.test")).toBeInTheDocument();
    expect(within(gmail).getAllByText("Needs reconnect").length).toBeGreaterThan(0);
    fireEvent.click(within(gmail).getByRole("button", { name: "Reconnect Gmail" }));
    await waitFor(() => expect(mocks.connectApp).toHaveBeenCalledWith("gmail", false));
    fireEvent.click(within(gmail).getByRole("button", { name: "Add another Gmail account" }));
    await waitFor(() => expect(mocks.connectApp).toHaveBeenCalledWith("gmail", true));
    fireEvent.click(within(gmail).getByRole("button", { name: "Make work@example.test the default" }));
    await waitFor(() => expect(mocks.makeDefaultAccount).toHaveBeenCalledWith("gmail", "acc2"));
  });

  it("checks an account and says what it found", async () => {
    mocks.listMyConnections.mockResolvedValue([{ app: "gmail", title: "Gmail", accounts: [account()] }]);
    mocks.checkAccount.mockResolvedValue({ status: "needs_reauth", error_code: "account_needs_reauth" });
    await shown();
    fireEvent.click(screen.getByRole("button", { name: "Check person@example.test" }));
    await waitFor(() => expect(screen.getByTestId("accounts-status")).toHaveTextContent("Reconnect it."));
  });

  it("names the apps that end with a disconnect before doing it", async () => {
    mocks.listMyConnections.mockResolvedValue([{ app: "gmail", title: "Gmail", accounts: [account()] }]);
    mocks.disconnectPreview.mockResolvedValue({ accounts: 1, also_ends: ["google-drive"] });
    mocks.disconnectApp.mockResolvedValue({ disconnected: true, revocation_pending: false, also_ended: ["google-drive"] });
    await shown();
    fireEvent.click(screen.getByRole("button", { name: "Disconnect Gmail" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Google Drive");
    expect(mocks.disconnectApp).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Disconnect" }));
    await waitFor(() => expect(mocks.disconnectApp).toHaveBeenCalledWith("gmail", ["google-drive"]));
  });

  it("has no accessibility violations", async () => {
    mocks.listMyConnections.mockResolvedValue([{ app: "gmail", title: "Gmail", accounts: [account()] }]);
    const view = render(<ConnectedAccountsSection />);
    await screen.findByText("person@example.test");
    await expectNoAxeViolations(view.container);
  }, AXE_TIMEOUT_MS);
});
