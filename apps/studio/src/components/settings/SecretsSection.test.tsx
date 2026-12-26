import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ listSecrets: vi.fn(), putSecret: vi.fn(), deleteSecret: vi.fn() }));
vi.mock("@/lib/secrets", async (importOriginal) => ({ ...(await importOriginal<object>()), ...mocks }));

import { SecretsSection } from "./SecretsSection";
import { ApiError } from "@/lib/api";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import { chooseRowAction, openRowMenu } from "@/test/rowMenu";

const FAKE = "fake-secret-value-000";
beforeEach(() => {
  mocks.listSecrets.mockReset().mockResolvedValue([{ name: "slack-token", created_at: "2026-11-17T00:00:00Z", updated_at: "2026-11-17T00:00:00Z" }]);
  mocks.putSecret.mockReset().mockResolvedValue({ restarted: [] });
  mocks.deleteSecret.mockReset().mockResolvedValue(undefined);
});
afterEach(() => cleanup());

/** Opens Add from the header and returns the Sheet. */
async function openAdd() {
  const [button] = screen.getAllByRole("button", { name: "Add secret" });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  return screen.findByRole("dialog", { name: "Add secret" });
}
async function openReplace(name = "slack-token") {
  await chooseRowAction(name, `Replace value of ${name}`);
  return screen.findByRole("dialog", { name: `Replace the value of ${name}` });
}
const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const submit = (name: "Add secret" | "Replace value") => fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name }));
/** Nowhere in the document: neither as text nor as an input's value. */
function expectGone(value: string) {
  expect(document.body.innerHTML).not.toContain(value);
  expect([...document.querySelectorAll("input")].map((input) => input.value)).not.toContain(value);
}

describe("SecretsSection", () => {
  it("lists names only, in a labelled region", async () => {
    render(<SecretsSection />);
    expect(await screen.findByText("slack-token")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Secrets" })).toBeInTheDocument();
  });

  it("shows an empty state", async () => {
    mocks.listSecrets.mockResolvedValue([]);
    render(<SecretsSection />);
    expect(await screen.findByText(/No secrets yet/)).toBeInTheDocument();
  });

  it("has no form under the list", async () => {
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    expect(screen.queryByTestId("secrets-form")).toBeNull();
    expect(screen.queryByLabelText("Secret value")).toBeNull();
  });

  it("adds from the header button with a masked value, then closes, reloads and says so", async () => {
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    await openAdd();
    type("Secret name", "github-token");
    const value = screen.getByLabelText("Secret value");
    expect(value).toHaveAttribute("type", "password");
    expect(value).toHaveAttribute("autocomplete", "new-password");
    type("Secret value", FAKE);
    submit("Add secret");
    await waitFor(() => expect(mocks.putSecret).toHaveBeenCalledWith("github-token", FAKE, [], { createOnly: true }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(mocks.listSecrets).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("secrets-status")).toHaveTextContent("Secret github-token saved. Use it as secret:github-token.");
    expectGone(FAKE);
  });

  it("keeps password managers out of the form and leaves nothing typed after a save", async () => {
    mocks.listSecrets.mockResolvedValue([]);
    render(<SecretsSection />);
    await screen.findByText("No secrets yet.");
    expect(screen.getAllByRole("button", { name: "Add secret" })).toHaveLength(2);
    await openAdd();
    const nameInput = screen.getByLabelText("Secret name") as HTMLInputElement;
    const valueInput = screen.getByLabelText("Secret value") as HTMLInputElement;
    expect(valueInput.getAttribute("autocomplete")).toBe("new-password");
    expect(valueInput.getAttribute("data-1p-ignore")).not.toBeNull();
    expect(nameInput.getAttribute("autocomplete")).toBe("off");
    fireEvent.change(nameInput, { target: { value: "pwd-x" } });
    fireEvent.change(valueInput, { target: { value: "hunter2" } });
    fireEvent.submit(screen.getByTestId("secrets-form"));
    await waitFor(() => expect(mocks.putSecret).toHaveBeenCalledWith("pwd-x", "hunter2", [], { createOnly: true }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expectGone("hunter2");
  });

  it("disables Add until name and value are given", async () => {
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    const dialog = await openAdd();
    expect(within(dialog).getByRole("button", { name: "Add secret" })).toBeDisabled();
  });

  it("drops what was typed when the sheet closes", async () => {
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    for (const open of [openAdd, openReplace]) {
      const dialog = await open();
      type("Secret value", FAKE);
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expectGone(FAKE);
      await open();
      expect(screen.getByLabelText("Secret value")).toHaveValue("");
      fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    }
    expect(mocks.putSecret).not.toHaveBeenCalled();
  });

  it("shows the error, keeps the sheet and clears the value on a failed add", async () => {
    mocks.putSecret.mockRejectedValue(new Error("Secret names are lowercase letters, digits and dashes."));
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    await openAdd();
    type("Secret name", "Bad");
    type("Secret value", FAKE);
    submit("Add secret");
    expect(await screen.findByRole("alert")).toHaveTextContent("lowercase");
    expect(screen.getByLabelText("Secret value")).toHaveValue("");
    expect(screen.getByLabelText("Secret name")).toHaveValue("Bad");
    expectGone(FAKE);
  });

  it("replaces a value from its row: fixed name, no tags, tags and access stay", async () => {
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    const dialog = await openReplace();
    expect(dialog).toHaveTextContent("The old value stops being used. Tags and access stay.");
    expect(within(dialog).queryByLabelText("Secret name")).toBeNull();
    expect(within(dialog).queryByLabelText("Tags (optional)")).toBeNull();
    type("Secret value", FAKE);
    submit("Replace value");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(mocks.putSecret.mock.calls).toEqual([["slack-token", FAKE]]);
    expect(mocks.listSecrets).toHaveBeenCalledTimes(2);
    expectGone(FAKE);
  });

  it("says what uses the secret being replaced", async () => {
    mocks.listSecrets.mockResolvedValue([{ name: "slack-token", created_at: "a", updated_at: "b", used_by: [{ server_id: "srv-1", name: "files" }] }]);
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    expect(await openReplace()).toHaveTextContent("Used by files.");
  });

  it("clears the value on a failed replace", async () => {
    mocks.putSecret.mockRejectedValue(new Error("The secret could not be saved (HTTP 500); try again."));
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    await openReplace();
    type("Secret value", FAKE);
    submit("Replace value");
    expect(await screen.findByRole("alert")).toHaveTextContent("HTTP 500");
    expect(screen.getByLabelText("Secret value")).toHaveValue("");
    expectGone(FAKE);
  });

  it("does not add over an existing name, and offers to replace its value", async () => {
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    await openAdd();
    type("Secret name", " slack-token ");
    type("Secret value", FAKE);
    expect(screen.getByRole("alert")).toHaveTextContent("A secret named slack-token already exists.");
    fireEvent.submit(screen.getByTestId("secrets-form"));
    expect(mocks.putSecret).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "Replace its value" }));
    expect(screen.getByRole("dialog", { name: "Replace the value of slack-token" })).toBeInTheDocument();
    expect(screen.queryByLabelText("Secret name")).toBeNull();
    submit("Replace value");
    await waitFor(() => expect(mocks.putSecret.mock.calls).toEqual([["slack-token", FAKE]]));
  });

  it("deletes after a confirm", async () => {
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    await chooseRowAction("slack-token", "Delete slack-token");
    const dialog = await screen.findByRole("dialog");
    expect(mocks.deleteSecret).not.toHaveBeenCalled();
    expect(dialog).toHaveTextContent("To change the value, use Replace value");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(mocks.deleteSecret).toHaveBeenCalledWith("slack-token"));
  });

  it("shows Used by with links to the servers and disables Delete while in use", async () => {
    mocks.listSecrets.mockResolvedValue([
      { name: "slack-token", created_at: "a", updated_at: "b", used_by: [{ server_id: "srv-1", name: "files" }] },
      { name: "free-token", created_at: "a", updated_at: "b", used_by: [] },
    ]);
    render(<SecretsSection />);
    const link = await screen.findByRole("link", { name: "files" });
    expect(link).toHaveAttribute("href", "/mcp/srv-1");
    await openRowMenu("slack-token");
    expect(screen.getByRole("menuitem", { name: "Delete slack-token" })).toHaveAttribute("aria-disabled", "true");
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    await openRowMenu("free-token");
    expect(screen.getByRole("menuitem", { name: "Delete free-token" })).not.toHaveAttribute("aria-disabled");
  });

  it("handles a 409 secret_in_use on delete: closes the dialog, names the servers, reloads", async () => {
    mocks.deleteSecret.mockRejectedValue(new ApiError(409, "In use by files."));
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    await chooseRowAction("slack-token", "Delete slack-token");
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByTestId("secrets-status")).toHaveTextContent("In use by files.");
    expect(mocks.listSecrets).toHaveBeenCalledTimes(2);
  });

  it("shows the notice, not an overwrite, when the API says the name was taken meanwhile", async () => {
    const taken = Object.assign(new ApiError(409, "A secret with that name already exists."), { apiCode: "secret_name_taken" });
    mocks.putSecret.mockRejectedValueOnce(taken);
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    await openAdd();
    type("Secret name", "new-token");
    type("Secret value", FAKE);
    mocks.listSecrets.mockResolvedValue([{ name: "new-token", created_at: "a", updated_at: "b" }]);
    submit("Add secret");
    expect(await screen.findByRole("alert")).toHaveTextContent("A secret named new-token already exists.");
    expect(screen.getByLabelText("Secret name")).toHaveValue("new-token");
    expect(screen.getByLabelText("Secret value")).toHaveValue("");
    expectGone(FAKE);
    await waitFor(() => expect(mocks.listSecrets).toHaveBeenCalledTimes(2));
    expect(within(screen.getByRole("dialog")).getByRole("button", { name: "Add secret" })).toBeDisabled();
    expect(mocks.putSecret.mock.calls).toEqual([["new-token", FAKE, [], { createOnly: true }]]);
    fireEvent.click(await screen.findByRole("button", { name: "Replace its value" }));
    expect(screen.getByRole("dialog", { name: "Replace the value of new-token" })).toBeInTheDocument();
  });

  it("reports the servers restarted by an update", async () => {
    mocks.putSecret.mockResolvedValue({ restarted: ["srv-1", "srv-2"] });
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    await openReplace();
    type("Secret value", FAKE);
    submit("Replace value");
    await waitFor(() => expect(screen.getByTestId("secrets-status")).toHaveTextContent(/Restarted 2 servers/));
  });

  it("has no axe violations, with the delete dialog open too", async () => {
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    await expectNoAxeViolations(document.body);
    await chooseRowAction("slack-token", "Delete slack-token");
    await screen.findByRole("dialog");
    await expectNoAxeViolations(document.body);
  }, AXE_TIMEOUT_MS);

  it("has no axe violations with the Add and Replace sheets open", async () => {
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    await openAdd();
    type("Secret name", "slack-token");
    await screen.findByRole("button", { name: "Replace its value" });
    await expectNoAxeViolations(document.body);
    fireEvent.click(screen.getByRole("button", { name: "Replace its value" }));
    await screen.findByRole("dialog", { name: "Replace the value of slack-token" });
    await expectNoAxeViolations(document.body);
  }, AXE_TIMEOUT_MS);

  it("searches names, what uses a secret and tags, and says when nothing matches", async () => {
    mocks.listSecrets.mockResolvedValue([
      { name: "slack-token", created_at: "a", updated_at: "b", tags: ["team:ops"], used_by: [{ server_id: "srv-1", name: "files" }] },
      { name: "crm-key", created_at: "a", updated_at: "b", used_by: [] },
    ]);
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    const search = screen.getByRole("searchbox", { name: "Search secrets" });
    const names = () => [...document.querySelectorAll("[data-secret]")].map((row) => row.getAttribute("data-secret"));
    for (const [query, expected] of [["CRM", ["crm-key"]], [" files ", ["slack-token"]], ["team:", ["slack-token"]]] as const) {
      fireEvent.change(search, { target: { value: query } });
      await waitFor(() => expect(names()).toEqual(expected));
    }
    fireEvent.change(search, { target: { value: "nothing" } });
    expect(await screen.findByTestId("datalist-no-match")).toHaveTextContent("No secret matches the search.");
    expect(screen.queryByTestId("secrets-empty")).toBeNull();
    expect(screen.getByRole("button", { name: "Add secret" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Clear search and show all rows" }));
    await waitFor(() => expect(names()).toEqual(["slack-token", "crm-key"]));
  });

  it("keeps the search across an add it hides, and still says the add happened", async () => {
    render(<SecretsSection />);
    await screen.findByText("slack-token");
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "slack" } });
    await openAdd();
    type("Secret name", "github-token");
    type("Secret value", FAKE);
    mocks.listSecrets.mockResolvedValue([
      { name: "slack-token", created_at: "a", updated_at: "b" },
      { name: "github-token", created_at: "a", updated_at: "b" },
    ]);
    submit("Add secret");
    await waitFor(() => expect(mocks.listSecrets).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("searchbox")).toHaveValue("slack");
    await waitFor(() => expect(screen.queryByText("github-token")).toBeNull());
    expect(screen.getByTestId("secrets-status")).toHaveTextContent("Secret github-token saved.");
  });

  it("shows no search box without rows", async () => {
    mocks.listSecrets.mockResolvedValue([]);
    render(<SecretsSection />);
    await screen.findByText("No secrets yet.");
    expect(screen.queryByRole("searchbox")).toBeNull();
  });
});
