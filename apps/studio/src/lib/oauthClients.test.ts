import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "./api";
import { clientsHidden, createOAuthClient, deleteOAuthClient, listOAuthClients, parseRedirectUris, setOAuthClientEnabled, updateOAuthClient, withoutClientSecret, type OAuthClient } from "./oauthClients";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const CLIENT: OAuthClient = {
  id: "oc_1", name: "ChatGPT", redirect_uris: ["https://chat.example.test/cb"], token_endpoint_auth_method: "client_secret_post",
  allowed_scopes: ["architect"], loopback_allowed: false, enabled: true, created_at: "2026-12-07T10:00:00Z", active_connections: 0,
};

let calls: Array<{ url: string; method: string; body: unknown; cache: unknown }>;
let answer: () => Response;

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer dev:t1:u1");
  calls = [];
  answer = () => json({});
  vi.stubGlobal("fetch", vi.fn(async (input: unknown, init?: RequestInit) => {
    calls.push({ url: String(input), method: init?.method ?? "GET", body: init?.body ? JSON.parse(String(init.body)) : null, cache: init?.cache });
    return answer();
  }));
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("oauthClients", () => {
  it("lists, creates (never cached: the answer holds a secret) and toggles through the platform route", async () => {
    answer = () => json({ items: [CLIENT] });
    expect(await listOAuthClients()).toEqual([CLIENT]);
    answer = () => json({ ...CLIENT, client_secret: "fake-secret" }, 201);
    const made = await createOAuthClient({ name: "ChatGPT", redirect_uris: CLIENT.redirect_uris, auth_method: "client_secret_post", allowed_scopes: ["architect"], loopback_allowed: false });
    expect(made.client_secret).toBe("fake-secret");
    answer = () => json({ ...CLIENT, enabled: false });
    expect((await setOAuthClientEnabled("oc 1", false)).enabled).toBe(false);
    expect(calls.map((c) => [c.method, c.url.split("/platform/oauth-clients")[1], c.cache])).toEqual([["GET", "", "no-store"], ["POST", "", "no-store"], ["PATCH", "/oc%201", "no-store"]]);
    expect(calls[1].body).toMatchObject({ auth_method: "client_secret_post", allowed_scopes: ["architect"] });
    expect(calls[2].body).toEqual({ enabled: false });
  });

  it("edits with a PATCH of the given fields and deletes with a DELETE that has no body to read", async () => {
    answer = () => json({ ...CLIENT, name: "Claude" });
    expect((await updateOAuthClient("oc_1", { name: "Claude" })).name).toBe("Claude");
    answer = () => new Response(null, { status: 204 });
    await expect(deleteOAuthClient("oc 1")).resolves.toBeUndefined();
    expect(calls.map((c) => [c.method, c.url.split("/platform/oauth-clients")[1], c.body])).toEqual([["PATCH", "/oc_1", { name: "Claude" }], ["DELETE", "/oc%201", null]]);
  });

  it("the listed client has no secret field, even when it came from the create answer", () => {
    const listed = withoutClientSecret({ ...CLIENT, client_secret: "fake-secret" });
    expect("client_secret" in listed).toBe(false);
    expect(JSON.stringify(listed)).not.toContain("fake-secret");
  });

  it("a 403 or 404 means the screen is hidden; any other failure does not", async () => {
    answer = () => json({ detail: "not allowed", code: "forbidden" }, 403);
    await expect(listOAuthClients()).rejects.toSatisfy(clientsHidden);
    answer = () => json({ detail: "x", code: "not_enabled" }, 404);
    await expect(listOAuthClients()).rejects.toSatisfy(clientsHidden);
    expect(clientsHidden(new ApiError(500, "boom"))).toBe(false);
    expect(clientsHidden(new Error("network"))).toBe(false);
  });

  it("splits redirect URIs on lines and commas without blanks or repeats", () => {
    expect(parseRedirectUris(" https://a.test/cb\nhttps://b.test/cb, https://a.test/cb\n\n")).toEqual(["https://a.test/cb", "https://b.test/cb"]);
  });
});
