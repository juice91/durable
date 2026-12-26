import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
vi.mock("next/navigation", async () => (await import("@/test/nextRouterMock")).navigationModule);
vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

import { ApiKeysSection } from "./ApiKeysSection";
import type { ApiKey } from "@/lib/apiKeys";
import type { OAuthGrant } from "@/lib/oauthConsent";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

function key(over: Partial<ApiKey> = {}): ApiKey {
  return {
    id: "k_plain", name: "Support site", prefix: "pos_k_plain_", status: "active", scopes: ["agui:run"], agent_ids: null, workflow_ids: null,
    allowed_origins: null, created_by: "u1", created_at: "2026-12-01T10:00:00Z", expires_at: null, revoked_at: null, last_used_at: null, ...over,
  };
}
const backingKey = (over: Partial<ApiKey> = {}) =>
  key({
    id: "k_conn", name: "ChatGPT (Alice)", prefix: "pos_k_conn_", scopes: ["architect"], oauth_grant_id: "og_1", oauth_active_grants: 1,
    expires_at: "2099-03-01T00:00:00Z", last_used_at: "2026-12-06T09:00:00Z", ...over,
  });
function grant(over: Partial<OAuthGrant> = {}): OAuthGrant {
  return {
    id: "og_1", client_id: "oc_1", client_name: "ChatGPT", backing_key_id: "k_conn", subject: "zitadel:alice", display_name: "Alice",
    scopes: ["architect"], created_at: "2026-12-01T10:00:00Z", expires_at: "2099-03-01T00:00:00Z", revoked_at: null, last_used_at: "2026-12-06T09:00:00Z", ...over,
  };
}

let keys: ApiKey[];
let grants: OAuthGrant[] | "off";
let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer dev:t1:u1");
  keys = [backingKey(), key()];
  grants = [grant()];
  fetchMock = vi.fn(async (input: string, init: RequestInit = {}) => {
    const url = String(input);
    const method = init.method ?? "GET";
    if (url.endsWith("/api/v1/api-keys") && method === "GET") return json({ items: keys });
    if (url.endsWith("/agent-access/oauth/grants?all=true")) return grants === "off" ? json({ detail: "x", code: "not_enabled" }, 404) : json({ items: grants });
    const revokeGrant = /\/agent-access\/oauth\/grants\/([^/]+)$/.exec(url);
    if (revokeGrant && method === "DELETE") {
      const id = revokeGrant[1];
      grants = (grants as OAuthGrant[]).map((g) => (g.id === id ? { ...g, revoked_at: "2026-12-07T10:00:00Z" } : g));
      keys = keys.map((k) => (k.oauth_grant_id === id ? { ...k, status: "revoked", revoked_at: "2026-12-07T10:00:00Z", oauth_active_grants: 0 } : k));
      return new Response(null, { status: 204 });
    }
    const revokeKey = /\/api\/v1\/api-keys\/([^/]+)$/.exec(url);
    if (revokeKey && method === "DELETE") {
      keys = keys.map((k) => (k.id === revokeKey[1] ? { ...k, status: "revoked", revoked_at: "2026-12-07T10:00:00Z", oauth_active_grants: 0 } : k));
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

const rowOf = async (id: string) => (await screen.findAllByTestId("api-key-row")).find((r) => r.getAttribute("data-api-key") === id)!;

describe("API keys: chat-product connections", () => {
  it("a backing key is labelled a connection, has no key to copy, and lists its grant as '<client> (<person>)'", async () => {
    render(<ApiKeysSection />);
    const row = await rowOf("k_conn");
    expect(within(row).getByTestId("api-key-connection")).toHaveTextContent("Connection");
    expect(within(row).queryByTestId("api-key-prefix")).toBeNull();
    expect(within(row).getByTestId("api-key-connection-note")).toHaveTextContent(/not by a person/);
    const grantRow = await within(row).findByTestId("api-key-grant");
    expect(within(grantRow).getByTestId("api-key-grant-label")).toHaveTextContent("ChatGPT (Alice)");
    expect(grantRow).toHaveTextContent(/Talk to the Architect/);
    expect(grantRow).toHaveTextContent("Last used");
    expect(grantRow).toHaveTextContent("Expires");
    // An ordinary key looks as it did.
    const plain = await rowOf("k_plain");
    expect(within(plain).queryByTestId("api-key-connection")).toBeNull();
    expect(within(plain).getByTestId("api-key-prefix")).toBeInTheDocument();
    expect(within(plain).queryByTestId("api-key-grants")).toBeNull();
  });

  it("Disconnect on the grant asks first and ends only that connection", async () => {
    render(<ApiKeysSection />);
    const row = await rowOf("k_conn");
    fireEvent.click(await within(row).findByTestId("api-key-grant-revoke"));
    expect(await screen.findByText("Disconnect ChatGPT (Alice)?")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(false);

    fireEvent.click(within(row).getByTestId("api-key-grant-revoke"));
    fireEvent.click(await screen.findByRole("button", { name: "Disconnect" }));
    await waitFor(() => expect(within(row).getByTestId("api-key-status")).toHaveTextContent("Revoked"));
    const del = fetchMock.mock.calls.filter(([, init]) => init?.method === "DELETE");
    expect(del).toHaveLength(1);
    expect(String(del[0][0])).toContain("/agent-access/oauth/grants/og_1");
    expect(within(row).queryByTestId("api-key-grant-revoke")).toBeNull();
    expect(screen.getByTestId("api-keys-status")).toHaveTextContent("ChatGPT (Alice) is disconnected");
  });

  it("revoking the connection's key says how many connections it cuts, by name; an ordinary key's dialog does not", async () => {
    render(<ApiKeysSection />);
    const row = await rowOf("k_conn");
    await within(row).findByTestId("api-key-grant");
    fireEvent.click(within(row).getByTestId("api-key-revoke"));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("This key backs 1 connection: ChatGPT (Alice).");
    expect(dialog).toHaveTextContent(/signed out at its next request/);
    fireEvent.click(within(dialog).getByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(within(row).getByTestId("api-key-status")).toHaveTextContent("Revoked"));

    const plain = await rowOf("k_plain");
    fireEvent.click(within(plain).getByTestId("api-key-revoke"));
    const second = await screen.findByRole("dialog");
    expect(second).not.toHaveTextContent(/connection/);
  });

  it("an ended connection is listed with its end date and no Disconnect", async () => {
    keys = [backingKey({ status: "revoked", revoked_at: "2026-12-02T00:00:00Z", oauth_active_grants: 0 })];
    grants = [grant({ revoked_at: "2026-12-02T00:00:00Z" })];
    render(<ApiKeysSection />);
    const grantRow = await screen.findByTestId("api-key-grant");
    expect(grantRow).toHaveTextContent(/Ended/);
    expect(within(grantRow).queryByTestId("api-key-grant-revoke")).toBeNull();
  });

  it("with MCP OAuth off the connection list is a 404: the keys still list, a backing key is still marked, nothing breaks", async () => {
    grants = "off";
    render(<ApiKeysSection />);
    const row = await rowOf("k_conn");
    expect(within(row).getByTestId("api-key-connection")).toBeInTheDocument();
    expect(within(row).queryByTestId("api-key-grants")).toBeNull();
    expect(screen.queryByTestId("api-keys-error")).toBeNull();
    fireEvent.click(within(row).getByTestId("api-key-revoke"));
    expect(await screen.findByRole("dialog")).toHaveTextContent("This key backs 1 connection.");
  });

  it("has no axe violations with a connection listed", async () => {
    const { container } = render(<ApiKeysSection />);
    await screen.findByTestId("api-key-grant");
    await expectNoAxeViolations(container);
  }, AXE_TIMEOUT_MS);
});

describe("Settings → API keys: search", () => {
  it("matches the name, the prefix, the access badges and a connection's name", async () => {
    keys = [backingKey(), key(), key({ id: "k_ci", name: "CI", prefix: "pos_zzz_", scopes: ["manage"] })];
    render(<ApiKeysSection />);
    await rowOf("k_ci");
    const ids = () => screen.queryAllByTestId("api-key-row").map((row) => row.getAttribute("data-api-key"));
    const search = screen.getByRole("searchbox", { name: "Search API keys" });
    for (const [query, expected] of [["SUPPORT", ["k_plain"]], ["zzz", ["k_ci"]], ["manage", ["k_ci"]], ["alice", ["k_conn"]]] as const) {
      fireEvent.change(search, { target: { value: query } });
      await waitFor(() => expect(ids()).toEqual(expected));
    }
    // A connection's key shows no prefix, so its prefix finds nothing.
    fireEvent.change(search, { target: { value: "pos_k_conn_" } });
    expect(await screen.findByTestId("datalist-no-match")).toHaveTextContent("No API key matches the search.");
    fireEvent.click(screen.getByRole("button", { name: "Clear search and show all rows" }));
    await waitFor(() => expect(ids()).toHaveLength(3));
  });
});
