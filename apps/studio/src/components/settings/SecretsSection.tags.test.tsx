import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ listSecrets: vi.fn(), putSecret: vi.fn(), deleteSecret: vi.fn(), setSecretTags: vi.fn() }));
vi.mock("@/lib/secrets", async (importOriginal) => ({ ...(await importOriginal<object>()), ...mocks }));

import { SecretsSection } from "./SecretsSection";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import { chooseRowAction } from "@/test/rowMenu";

const FAKE = "fake-secret-value-000";
const secret = (name: string, extra: object = {}) => ({
  name, created_at: "2026-11-17T00:00:00Z", updated_at: "2026-11-17T00:00:00Z", used_by: [], tags: [], usages: [], unused: true,
  incomplete: false, ...extra,
});
const LIST = [
  secret("crm", {
    tags: ["env:prod", "team:sales"], unused: false,
    usages: [
      { kind: "workflow", id: "wf-1", name: "Poster", archived: false, draft: true, versions: [1, 2], latest_version: 2, via: [] },
      { kind: "agent", id: "ag-1", name: "Helper", archived: false, draft: false, versions: [], latest_version: 1, via: [{ workflow_id: "wf-2", name: "Child", version: 3 }] },
      { kind: "mcp_server", id: "srv-1", name: "files", archived: false },
      { kind: "connection", id: "c-1", name: "Repo", archived: false },
      { kind: "webhook_trigger", id: "t-1", name: "push", archived: true, workflow_id: "wf-1" },
      { kind: "oauth_client", id: "google", name: "google", archived: false },
    ],
  }),
  secret("idle", { tags: ["env:dev"] }),
  secret("hidden", { unused: false }),
];

beforeEach(() => {
  mocks.listSecrets.mockReset().mockResolvedValue(LIST);
  mocks.putSecret.mockReset().mockResolvedValue({ restarted: [] });
  mocks.setSecretTags.mockReset().mockResolvedValue({ name: "idle", tags: ["old"] });
});
afterEach(() => cleanup());

const row = (name: string) => document.querySelector<HTMLElement>(`[data-secret="${name}"]`) as HTMLElement;
const names = () => [...document.querySelectorAll("[data-secret]")].map((item) => item.getAttribute("data-secret"));

describe("SecretsSection: tags and where a secret is used", () => {
  it("asks the API for usages and lists every use with a link", async () => {
    render(<SecretsSection />);
    await screen.findByText("crm");
    expect(mocks.listSecrets).toHaveBeenCalledWith({ usages: true });
    const used = within(within(row("crm")).getByRole("list", { name: "Used by, crm" }));
    expect(used.getByRole("link", { name: "Poster" })).toHaveAttribute("href", "/workflows/wf-1");
    expect(used.getByRole("link", { name: "Helper" })).toHaveAttribute("href", "/agents/ag-1/access");
    expect(used.getByRole("link", { name: "files" })).toHaveAttribute("href", "/mcp/srv-1");
    expect(used.getByRole("link", { name: "Repo" })).toHaveAttribute("href", "/settings?tab=connections&connection=Repo");
    expect(used.getByRole("link", { name: "push" })).toHaveAttribute("href", "/webhooks");
    expect(used.getByRole("link", { name: "google" })).toHaveAttribute("href", "/settings?tab=apps");
    expect(row("crm")).toHaveTextContent("draft, v1, v2");
    expect(row("crm")).toHaveTextContent("through Child v3");
    expect(row("crm")).toHaveTextContent("archived");
  });

  it("marks an unused secret, and says when the uses are ones the caller cannot see", async () => {
    render(<SecretsSection />);
    await screen.findByText("crm");
    expect(within(row("idle")).getByText("Unused")).toBeInTheDocument();
    expect(row("hidden")).toHaveTextContent("Used by resources you cannot see");
    expect(within(row("hidden")).queryByText("Unused")).toBeNull();
  });

  it("says when some uses could not be checked", async () => {
    mocks.listSecrets.mockResolvedValue([secret("crm", { unused: false, incomplete: true })]);
    render(<SecretsSection />);
    await screen.findByText("crm");
    expect(screen.getByTestId("secrets-incomplete")).toHaveTextContent("could not be checked");
  });

  it("filters by tag and by unused", async () => {
    render(<SecretsSection />);
    await screen.findByText("crm");
    const filters = within(screen.getByRole("group", { name: "Filter secrets" }));
    fireEvent.click(filters.getByRole("button", { name: "env:prod" }));
    expect(names()).toEqual(["crm"]);
    expect(filters.getByRole("button", { name: "env:prod" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(filters.getByRole("checkbox", { name: "Unused only" }));
    expect(names()).toEqual([]);
    expect(screen.getByTestId("datalist-no-match")).toBeInTheDocument();
    fireEvent.click(filters.getByRole("button", { name: "env:prod" }));
    expect(names()).toEqual(["idle"]);
  });

  it("combines the search with the tag filter and Unused only", async () => {
    render(<SecretsSection />);
    await screen.findByText("crm");
    const filters = within(screen.getByRole("group", { name: "Filter secrets" }));
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "env:" } });
    await waitFor(() => expect(names()).toEqual(["crm", "idle"]));
    fireEvent.click(filters.getByRole("button", { name: "env:prod" }));
    expect(names()).toEqual(["crm"]);
    fireEvent.click(filters.getByRole("button", { name: "env:prod" }));
    fireEvent.click(filters.getByRole("checkbox", { name: "Unused only" }));
    expect(names()).toEqual(["idle"]);
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "poster" } });
    await waitFor(() => expect(names()).toEqual([]));
    expect(screen.getByTestId("datalist-no-match")).toHaveTextContent("No secret matches the search.");
    fireEvent.click(filters.getByRole("checkbox", { name: "Unused only" }));
    expect(names()).toEqual(["crm"]);
  });

  it("creates a secret with the tags typed beside the masked value", async () => {
    render(<SecretsSection />);
    await screen.findByText("crm");
    fireEvent.click(screen.getByRole("button", { name: "Add secret" }));
    fireEvent.change(screen.getByLabelText("Secret name"), { target: { value: "new-one" } });
    fireEvent.change(screen.getByLabelText("Secret value"), { target: { value: FAKE } });
    fireEvent.change(screen.getByLabelText("Tags (optional)"), { target: { value: "env:prod, rotate" } });
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Add secret" }));
    await waitFor(() => expect(mocks.putSecret).toHaveBeenCalledWith("new-one", FAKE, ["env:prod", "rotate"], { createOnly: true }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(document.body.textContent).not.toContain(FAKE);
  });

  it("edits the tags later, without a value", async () => {
    render(<SecretsSection />);
    await screen.findByText("crm");
    await chooseRowAction("idle", "Edit tags of idle");
    const input = screen.getByLabelText("Tags of idle");
    expect(input).toHaveValue("env:dev");
    fireEvent.change(input, { target: { value: "old" } });
    fireEvent.click(screen.getByRole("button", { name: "Save tags" }));
    await waitFor(() => expect(mocks.setSecretTags).toHaveBeenCalledWith("idle", ["old"]));
    await waitFor(() => expect(screen.queryByLabelText("Tags of idle")).toBeNull());
    expect(screen.getByTestId("secrets-status")).toHaveTextContent("Tags of idle saved.");
    expect(mocks.putSecret).not.toHaveBeenCalled();
  });

  it("keeps the tag editor open with the reason when saving fails", async () => {
    mocks.setSecretTags.mockRejectedValue(new Error("Tags are a word or key:value."));
    render(<SecretsSection />);
    await screen.findByText("crm");
    await chooseRowAction("idle", "Edit tags of idle");
    fireEvent.click(screen.getByRole("button", { name: "Save tags" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("key:value");
    expect(screen.getByLabelText("Tags of idle")).toBeInTheDocument();
  });

  it("names what still refers to a secret before deleting it", async () => {
    render(<SecretsSection />);
    await screen.findByText("crm");
    await chooseRowAction("crm", "Delete crm");
    expect(await screen.findByRole("dialog")).toHaveTextContent("Still referred to by Poster, Helper, files, Repo, google");
  });

  it("has no axe violations with tags, uses and the tag editor", async () => {
    render(<SecretsSection />);
    await screen.findByText("crm");
    await chooseRowAction("idle", "Edit tags of idle");
    await expectNoAxeViolations(document.body);
  }, AXE_TIMEOUT_MS);
});
