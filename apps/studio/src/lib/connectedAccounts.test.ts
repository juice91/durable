import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AccountsError, completeConnect, connectApp, disconnectApp, listApps, listDirectory, listMyConnections, listProviderSetup, putOAuthClient, takeLanding,
} from "./connectedAccounts";

const answer = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

afterEach(() => vi.unstubAllGlobals());

describe("takeLanding", () => {
  const at = (url: string) => {
    window.history.replaceState(null, "", url);
    return takeLanding(window);
  };

  it("reads the flow and ticket from the fragment and removes them from the address at once", () => {
    const landing = at("/settings?tab=connected-accounts#flow=f1&ticket=fake-ticket");
    expect(landing).toEqual({ kind: "complete", flow: "f1", ticket: "fake-ticket" });
    expect(window.location.href).not.toContain("fake-ticket");
    expect(window.location.search).toBe("?tab=connected-accounts");
    expect(takeLanding(window)).toBeNull();
  });

  it("reads a failed sign-in and drops the marker", () => {
    expect(at("/settings?tab=connected-accounts&status=failed")).toEqual({ kind: "failed" });
    expect(window.location.search).toBe("?tab=connected-accounts");
  });

  it("is nothing otherwise", () => {
    expect(at("/settings?tab=connected-accounts#flow=f1")).toBeNull();
  });
});

describe("the requests", () => {
  it("names the return page and never sends an address", async () => {
    const fetch = vi.fn().mockResolvedValue(answer(200, { flow_id: "f1", authorization_url: "https://provider.test/auth" }));
    vi.stubGlobal("fetch", fetch);
    await connectApp("gmail", true);
    const [url, init] = fetch.mock.calls[0];
    expect(String(url)).toMatch(/\/api\/v1\/me\/apps\/gmail\/connect$/);
    expect(JSON.parse(init.body)).toEqual({ return_to: "studio", another_account: true });
  });

  it("sends every read to the /api/v1 root, not to Studio's own origin", async () => {
    const fetch = vi.fn().mockImplementation(async () => answer(200, { items: [] }));
    vi.stubGlobal("fetch", fetch);
    await listApps();
    await listDirectory();
    await listProviderSetup();
    await listMyConnections();
    const urls = fetch.mock.calls.map(([url]) => String(url));
    expect(urls).toHaveLength(4);
    expect(urls[0]).toMatch(/\/api\/v1\/apps$/);
    expect(urls[1]).toMatch(/\/api\/v1\/app-directory$/);
    expect(urls[2]).toMatch(/\/api\/v1\/oauth-clients$/);
    expect(urls[3]).toMatch(/\/api\/v1\/me\/connections$/);
  });

  it("keeps the server's code and the apps a disconnect would also end", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
      answer(409, { detail: "confirm them", code: "disconnect_confirm_required", errors: ["google-drive"] }),
    ));
    const error = await disconnectApp("gmail", []).catch((reason: unknown) => reason as AccountsError);
    expect(error).toBeInstanceOf(AccountsError);
    expect((error as AccountsError).code).toBe("disconnect_confirm_required");
    expect((error as AccountsError).alsoEnds).toEqual(["google-drive"]);
  });

  it("sends the ticket in the body only, and a client's secret as a reference", async () => {
    const fetch = vi.fn().mockImplementation(async () => answer(200, { app: "gmail", account: {} }));
    vi.stubGlobal("fetch", fetch);
    await completeConnect("f1", "fake-ticket");
    expect(String(fetch.mock.calls[0][0])).not.toContain("fake-ticket");
    expect(String(fetch.mock.calls[0][0])).toContain("/api/v1/");
    await putOAuthClient("google", { client_id: "c1", secretName: "google-client", capabilities: ["gmail.read"] });
    expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({
      client_id: "c1", client_secret_ref: "secret:google-client", capabilities: ["gmail.read"], confirm_new_client: false,
    });
  });
});
