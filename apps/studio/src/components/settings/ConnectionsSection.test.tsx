import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const nav = vi.hoisted(() => ({ search: "" }));
vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams(nav.search) }));
const mocks = vi.hoisted(() => ({
  listConnections: vi.fn(),
  listServices: vi.fn(),
  updateConnection: vi.fn(),
  deleteConnection: vi.fn(),
  checkConnection: vi.fn(),
  listSecrets: vi.fn(),
  listAdapters: vi.fn(),
  sourceKnowledgeBases: vi.fn(),
}));
vi.mock("@/lib/connections", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  listConnections: mocks.listConnections,
  listServices: mocks.listServices,
  updateConnection: mocks.updateConnection,
  deleteConnection: mocks.deleteConnection,
  checkConnection: mocks.checkConnection,
}));
vi.mock("@/lib/secrets", async (importOriginal) => ({ ...(await importOriginal<object>()), listSecrets: mocks.listSecrets }));
vi.mock("@/lib/kbSources", async (importOriginal) => ({ ...(await importOriginal<object>()), listAdapters: mocks.listAdapters, sourceKnowledgeBases: mocks.sourceKnowledgeBases }));

import { ConnectionError, type Connection, type ServiceInfo } from "@/lib/connections";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import { chooseRowAction } from "@/test/rowMenu";
import { ConnectionsSection } from "./ConnectionsSection";

const T = "2026-11-18T10:00:00Z";
const SERVICES: ServiceInfo[] = [
  { id: "github", title: "GitHub", kind: "api_token", base_url: "https://api.github.com", own_base_url: true, fields: [{ key: "token", title: "Access token", required: false, help: null }], settings: [], usable_in_steps: true },
  { id: "custom", title: "Custom service", kind: null, base_url: null, own_base_url: true, fields: [], settings: [], usable_in_steps: true },
];
const row = (over: Partial<Connection>): Connection => ({
  id: "c1", name: "crm", kind: "api_token", service: "custom", base_url: "https://api.hubapi.com", config: { provider: "custom" },
  credential_refs: { token: "secret:crm-token" }, enabled: true, last_used_at: T, last_checked_at: T, last_status: "ok", last_error_code: null,
  created_at: T, updated_at: T, used_by: [], unused: true, ...over,
});
const CRM = row({ used_by: [{ kind: "workflow", id: "w1", name: "Sync CRM" }, { kind: "agent", id: "a1", name: "Support bot" }, { kind: "knowledge_source", id: "s1", name: "Parts" }], unused: false });
const DOCS = row({ id: "c2", name: "github-docs", service: "github", base_url: "https://api.github.com", used_by: [], unused: false, last_used_at: null });
const OLD = row({ id: "c3", name: "old-crm", used_by: [], unused: true, last_used_at: null });

beforeEach(() => {
  nav.search = "";
  mocks.listConnections.mockReset().mockResolvedValue([CRM, DOCS, OLD]);
  mocks.listServices.mockReset().mockResolvedValue(SERVICES);
  mocks.updateConnection.mockReset().mockResolvedValue(CRM);
  mocks.deleteConnection.mockReset().mockResolvedValue(undefined);
  mocks.checkConnection.mockReset().mockResolvedValue({ ok: true, status: 200, checked_at: T, error_code: null });
  mocks.listSecrets.mockReset().mockResolvedValue([]);
  mocks.listAdapters.mockReset().mockResolvedValue([]);
  mocks.sourceKnowledgeBases.mockReset().mockResolvedValue({ s1: "kb1" });
});
afterEach(() => cleanup());

async function rowOf(name: string): Promise<HTMLElement> {
  return (await screen.findByText(name, { selector: "[data-connection-name]" })).closest("tr") as HTMLElement;
}
const shown = () => [...document.querySelectorAll("[data-connection]")].map((item) => item.getAttribute("data-connection"));

describe("the connections list", () => {
  it("shows service, status, users and last use", async () => {
    render(<ConnectionsSection />);
    expect(screen.getByRole("region", { name: "Connections" })).toBeInTheDocument();
    const crm = await rowOf("crm");
    for (const header of ["Name", "Service", "Status", "Used by", "Last used"]) {
      expect(screen.getByRole("columnheader", { name: new RegExp(header) })).toBeInTheDocument();
    }
    expect(within(crm).getByText("Custom service")).toBeInTheDocument();
    expect(within(crm).getByText("api.hubapi.com")).toBeInTheDocument();
    expect(within(crm).getByText("OK")).toBeInTheDocument();
    expect(within(crm).getByRole("link", { name: "Sync CRM" })).toHaveAttribute("href", "/workflows/w1");
    expect(within(crm).getByRole("link", { name: "Support bot" })).toHaveAttribute("href", "/agents/a1/access");
    await waitFor(() => expect(within(crm).getByRole("link", { name: "Parts" })).toHaveAttribute("href", "/knowledge/kb1?tab=sources"));
    expect(within(await rowOf("old-crm")).getAllByText("Unused").length).toBeGreaterThan(0);
    expect(within(await rowOf("old-crm")).getByText("Never")).toBeInTheDocument();
  });

  it("says under the name, for a narrow screen that hides the column, whether it is used", async () => {
    render(<ConnectionsSection />);
    const under = async (name: string) => within(await rowOf(name)).getByTestId("connection-use-narrow");
    expect(await under("crm")).toHaveTextContent("3 users");
    expect(await under("crm")).toHaveClass("sm:hidden");
    expect(await under("old-crm")).toHaveTextContent("Unused");
    expect(await under("github-docs")).toHaveTextContent("In use");
    expect(within(await rowOf("crm")).getByRole("link", { name: "Sync CRM" }).closest("td")).toHaveClass("hidden", "sm:table-cell");
  });

  it("does not call a connection unused when its users are hidden from the viewer", async () => {
    render(<ConnectionsSection />);
    const docs = await rowOf("github-docs");
    expect(within(docs).queryByText("Unused")).toBeNull();
    expect(within(docs).getByText("Used by resources you cannot see")).toBeInTheDocument();
  });

  it("asks for the usages", async () => {
    render(<ConnectionsSection />);
    await rowOf("crm");
    expect(mocks.listConnections).toHaveBeenCalledWith({ usages: true });
  });

  it("searches by name or service", async () => {
    render(<ConnectionsSection />);
    await rowOf("crm");
    const search = screen.getByRole("searchbox", { name: "Search connections" });
    for (const [query, expected] of [["OLD", ["c3"]], ["github", ["c2"]], ["custom", ["c1", "c3"]]] as const) {
      fireEvent.change(search, { target: { value: query } });
      await waitFor(() => expect(shown()).toEqual(expected));
    }
  });

  it("starts searched for the connection a link names", async () => {
    nav.search = "connection=old-crm";
    render(<ConnectionsSection />);
    await rowOf("old-crm");
    expect(screen.getByRole("searchbox", { name: "Search connections" })).toHaveValue("old-crm");
    expect(shown()).toEqual(["c3"]);
  });

  it("words the stored error code", async () => {
    mocks.listConnections.mockResolvedValue([row({ last_status: "error", last_error_code: "connection_test_failed" })]);
    render(<ConnectionsSection />);
    const crm = await rowOf("crm");
    expect(within(crm).getByText("Error")).toBeInTheDocument();
    expect(crm).toHaveTextContent("The service answered with an error.");
  });

  it("shows a check's answer with the HTTP status", async () => {
    render(<ConnectionsSection />);
    await rowOf("crm");
    await chooseRowAction("crm", "Check crm");
    expect(await screen.findByTestId("connection-check")).toHaveTextContent("Connection OK (HTTP 200).");
  });

  it("disables and enables", async () => {
    render(<ConnectionsSection />);
    await rowOf("crm");
    await chooseRowAction("crm", "Disable crm");
    await waitFor(() => expect(mocks.updateConnection).toHaveBeenCalledWith("c1", { enabled: false }));
  });

  it("names and links what uses the connection when a delete is refused", async () => {
    mocks.deleteConnection.mockRejectedValue(new ConnectionError(409, "connection_in_use", "The connection is in use.", [{ kind: "workflow", id: "w1", name: "Sync CRM" }]));
    render(<ConnectionsSection />);
    await rowOf("crm");
    await chooseRowAction("crm", "Delete crm");
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("Change or remove these first.");
    expect(within(alert).getByRole("link", { name: "Sync CRM" })).toHaveAttribute("href", "/workflows/w1");
  });

  it("deletes after a confirm", async () => {
    render(<ConnectionsSection />);
    await rowOf("old-crm");
    await chooseRowAction("old-crm", "Delete old-crm");
    const dialog = await screen.findByRole("dialog");
    expect(mocks.deleteConnection).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(mocks.deleteConnection).toHaveBeenCalledWith("c3"));
  });

  it("opens the form to add and to edit", async () => {
    render(<ConnectionsSection />);
    await rowOf("crm");
    fireEvent.click(screen.getByRole("button", { name: "Add connection" }));
    expect(await screen.findByRole("dialog")).toHaveAccessibleName("Add connection");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await chooseRowAction("crm", "Edit crm");
    expect(await screen.findByRole("dialog")).toHaveAccessibleName("Edit crm");
  });

  it("says when there is none", async () => {
    mocks.listConnections.mockResolvedValue([]);
    render(<ConnectionsSection />);
    expect(await screen.findByText(/No connections yet/)).toBeInTheDocument();
  });

  it("has no axe violations", async () => {
    render(<ConnectionsSection />);
    await rowOf("crm");
    await expectNoAxeViolations(document.body);
  }, AXE_TIMEOUT_MS);
});
