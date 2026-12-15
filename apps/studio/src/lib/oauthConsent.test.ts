import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { approveConsent, connectionLabel, denyConsent, grantStatus, listAllGrants, listMyGrants, lookupConsent, revokeMyGrant, scopeText } from "./oauthConsent";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

let calls: Array<{ url: string; method: string; body: unknown; credentials: unknown }>;
let answer: () => Response;

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer dev:t1:u1");
  calls = [];
  answer = () => json({});
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: unknown, init?: RequestInit) => {
      calls.push({ url: String(input), method: init?.method ?? "GET", body: init?.body ? JSON.parse(String(init.body)) : null, credentials: init?.credentials });
      return answer();
    }),
  );
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("oauthConsent", () => {
  it("looks a code up by itself, trimmed, and sends the cookie along", async () => {
    answer = () => json({ request_id: "r1", client_name: "Chat", redirect_host: "chat.example.test", scopes: ["architect"], resource: "x", same_browser: true, expires_at: "2026-12-06T10:00:00Z" });
    const view = await lookupConsent(" ABCD-EFGH ");
    expect(view.same_browser).toBe(true);
    expect(calls[0]).toMatchObject({ method: "POST", body: { code: "ABCD-EFGH" }, credentials: "same-origin" });
    expect(calls[0].url).toContain("/api/v1/agent-access/oauth/requests/lookup");
  });

  it("approves with only the ticked scopes and no same-browser claim of its own", async () => {
    answer = () => json({ grant_id: "g1", redirect_to: null }, 201);
    await expect(approveConsent("r 1", ["architect"])).resolves.toEqual({ grant_id: "g1", redirect_to: null });
    expect(calls[0].url).toContain("/requests/r%201/approve");
    expect(calls[0].body).toEqual({ scopes: ["architect"] });
  });

  it("denies, lists and revokes", async () => {
    answer = () => new Response(null, { status: 204 });
    await denyConsent("r1");
    await revokeMyGrant("g1");
    expect(calls.map((c) => [c.method, c.url.split("/oauth")[1]])).toEqual([["POST", "/requests/r1/deny"], ["DELETE", "/grants/g1"]]);
    answer = () => json({ items: [{ id: "g1" }] });
    expect(await listMyGrants()).toEqual([{ id: "g1" }]);
  });

  it("passes on the redirect the server gives the same browser, and none from a 204", async () => {
    answer = () => json({ redirect_to: "https://chat.example.test/cb?error=access_denied" });
    await expect(denyConsent("r1")).resolves.toBe("https://chat.example.test/cb?error=access_denied");
    answer = () => new Response(null, { status: 204 });
    await expect(denyConsent("r1")).resolves.toBeNull();
  });

  it("raises the API's refusal with its status", async () => {
    answer = () => json({ code: "locked_out", detail: "Too many attempts" }, 429);
    await expect(lookupConsent("AAAA-BBBB")).rejects.toMatchObject({ status: 429 });
    answer = () => json({ code: "not_enabled" }, 404);
    await expect(lookupConsent("AAAA-BBBB")).rejects.toMatchObject({ status: 404 });
  });

  it("words the architect scope as the consent card must and passes unknown scopes through", () => {
    expect(scopeText("architect")).toBe("Talk to the Architect, read this workspace (agents, workflows, runs with their input and output, knowledge, shared memory and approvals), approve the publish cards of workflows designed in this chat, and start published workflows or change schedules after you approve each one");
    expect(scopeText("future")).toBe("future");
  });

  it("lists every connection of the tenant with ?all=true, and an answer without items is an empty list", async () => {
    answer = () => json({ items: [{ id: "g1" }, { id: "g2" }] });
    expect((await listAllGrants()).map((g) => g.id)).toEqual(["g1", "g2"]);
    expect(calls[0].url).toMatch(/\/agent-access\/oauth\/grants\?all=true$/);
    answer = () => json({});
    expect(await listMyGrants()).toEqual([]);
  });

  it("names a connection by client and person, and tells a live one from an ended or lapsed one", () => {
    expect(connectionLabel({ client_name: "ChatGPT", display_name: "Alice" })).toBe("ChatGPT (Alice)");
    expect(connectionLabel({ client_name: null, display_name: "Alice" })).toBe("Unknown app (Alice)");
    const now = Date.parse("2026-12-07T00:00:00Z");
    expect(grantStatus({ revoked_at: null, expires_at: "2027-01-01T00:00:00Z" }, now)).toBe("active");
    expect(grantStatus({ revoked_at: null, expires_at: "2026-12-01T00:00:00Z" }, now)).toBe("expired");
    expect(grantStatus({ revoked_at: "2026-12-02T00:00:00Z", expires_at: "2027-01-01T00:00:00Z" }, now)).toBe("revoked");
  });
});
