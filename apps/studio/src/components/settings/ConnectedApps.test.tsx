import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import type { OAuthGrant } from "@/lib/oauthConsent";
import { ConnectedApps } from "./ConnectedApps";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

function grant(over: Partial<OAuthGrant> = {}): OAuthGrant {
  return {
    id: "og_1", client_id: "oc_1", client_name: "ChatGPT", backing_key_id: "k1", subject: "zitadel:alice", display_name: "Alice",
    scopes: ["architect"], created_at: "2026-12-01T10:00:00Z", expires_at: "2099-03-01T10:00:00Z", revoked_at: null, last_used_at: "2026-12-06T09:00:00Z", ...over,
  };
}

let stored: OAuthGrant[];
let mode: "ok" | "off" | "fail";
let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer dev:t1:u1");
  stored = [grant()];
  mode = "ok";
  fetchMock = vi.fn(async (input: string, init: RequestInit = {}) => {
    const url = String(input);
    if (mode === "off") return json({ detail: "OAuth for the MCP endpoint is not enabled", code: "not_enabled" }, 404);
    if (mode === "fail") return json({ detail: "database unavailable" }, 500);
    if (url.endsWith("/agent-access/oauth/grants") && (init.method ?? "GET") === "GET") return json({ items: stored });
    const del = /\/agent-access\/oauth\/grants\/([^/]+)$/.exec(url);
    if (del && init.method === "DELETE") {
      stored = stored.map((g) => (g.id === del[1] ? { ...g, revoked_at: "2026-12-07T10:00:00Z" } : g));
      return new Response(null, { status: 204 });
    }
    return json({ detail: "not found" }, 404);
  });
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

describe("Connected apps (profile)", () => {
  it("lists my connections in plain words: client, what it may do, connected, last used, expires", async () => {
    render(<ConnectedApps />);
    const row = await screen.findByTestId("connected-app");
    expect(row).toHaveTextContent("ChatGPT");
    expect(row).toHaveTextContent(/Talk to the Architect/);
    expect(row).not.toHaveTextContent("architect,"); // the scope sentence, not the bare name
    const headers = screen.getAllByRole("columnheader").map((th) => th.textContent);
    expect(headers).toEqual(["App", "What it may do", "Connected", "Actions"]);
    expect(row).toHaveTextContent(/Last used .*Expires /);
    for (const iso of [stored[0].created_at, stored[0].last_used_at!, stored[0].expires_at]) {
      expect(within(row).getByTitle(new Date(iso).toLocaleString())).toBeInTheDocument();
    }
    // Only the own list is asked for: never `all`.
    expect(fetchMock.mock.calls.map(([u]) => String(u)).every((u) => !u.includes("all=true"))).toBe(true);
  });

  it("searches by app name or what it may do, and leaves / to the Profile tab's API keys", async () => {
    stored = [grant(), grant({ id: "og_2", client_name: "Claude", scopes: ["mcp:other"] })];
    render(<ConnectedApps />);
    const box = await screen.findByRole("searchbox", { name: "Search by name or access" });
    await act(async () => {}); // the shortcut listener attaches in an effect
    fireEvent.keyDown(document.body, { key: "/" });
    expect(document.activeElement).not.toBe(box);
    for (const query of ["chatgpt", "the Architect"]) {
      fireEvent.change(box, { target: { value: query } });
      await waitFor(() => expect(screen.queryByText("Claude")).toBeNull());
      expect(screen.getByText("ChatGPT")).toBeInTheDocument();
      fireEvent.change(box, { target: { value: "" } });
      await screen.findByText("Claude");
    }
    fireEvent.change(box, { target: { value: "nothing like it" } });
    expect(await screen.findByText("No app matches the search.", { selector: "td span" })).toBeInTheDocument();
  });

  it("an ended connection is not listed; with none the block explains what a connected app is", async () => {
    stored = [grant({ revoked_at: "2026-12-02T10:00:00Z" }), grant({ id: "og_2", expires_at: "2020-01-01T00:00:00Z" })];
    render(<ConnectedApps />);
    const empty = await screen.findByTestId("connected-apps-empty");
    expect(empty).toHaveTextContent(/chat product/i);
    expect(within(empty).getByRole("link", { name: "Approve a connection" })).toHaveAttribute("href", "/connect/approve");
    expect(screen.queryByTestId("connected-app")).toBeNull();
  });

  it("Disconnect asks first; Cancel keeps the connection, confirming ends it and the row goes", async () => {
    render(<ConnectedApps />);
    fireEvent.click(await screen.findByTestId("connected-app-disconnect"));
    expect(await screen.findByText("Disconnect ChatGPT?")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(false);

    fireEvent.click(screen.getByTestId("connected-app-disconnect"));
    fireEvent.click(await screen.findByRole("button", { name: "Disconnect" }));
    await waitFor(() => expect(screen.queryByTestId("connected-app")).toBeNull());
    const deleted = fetchMock.mock.calls.find(([, init]) => init?.method === "DELETE");
    expect(String(deleted![0])).toContain("/agent-access/oauth/grants/og_1");
    expect(screen.getByTestId("connected-apps-status")).toHaveTextContent("ChatGPT is disconnected");
  });

  it("says so, and offers no list, when MCP OAuth is not enabled on the platform (404)", async () => {
    mode = "off";
    render(<ConnectedApps />);
    expect(await screen.findByTestId("connected-apps-off")).toHaveTextContent(/not enabled on this platform/);
    expect(screen.queryByTestId("connected-apps-empty")).toBeNull();
  });

  it("a failed read shows the reason and a Retry", async () => {
    mode = "fail";
    render(<ConnectedApps />);
    expect(await screen.findByTestId("connected-apps-error")).toHaveTextContent("database unavailable");
    mode = "ok";
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByTestId("connected-app")).toBeInTheDocument();
  });

  it("has no accessibility violations (list and confirm dialog)", async () => {
    const { container } = render(<ConnectedApps />);
    await screen.findByTestId("connected-app");
    await expectNoAxeViolations(container);
    fireEvent.click(screen.getByTestId("connected-app-disconnect"));
    await screen.findByText("Disconnect ChatGPT?");
    await expectNoAxeViolations(screen.getByRole("dialog"));
  }, AXE_TIMEOUT_MS);
});
