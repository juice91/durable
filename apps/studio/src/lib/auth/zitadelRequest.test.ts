// The ZITADEL sign-in request, pinned: the same settings (EAP_STUDIO_AUTH=zitadel and EAP_STUDIO_ZITADEL_*) must send the
// browser to the same authorize URL, parameter for parameter and in the same order. Written against the ZITADEL-only
// client, before `zitadel` became a preset of the generic OIDC mode.
import { webcrypto } from "node:crypto";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { runtimeSettings } from "../runtimeConfigScript";
import { createOidcClient } from "./oidc";

const ISSUER = "https://auth.example.test";
const ENV = {
  EAP_STUDIO_AUTH: "zitadel",
  EAP_STUDIO_ZITADEL_ISSUER: `${ISSUER}/`,
  EAP_STUDIO_ZITADEL_CLIENT_ID: "studio-client",
  EAP_STUDIO_ZITADEL_PROJECT_ID: "proj-1",
  NODE_ENV: "production",
};

beforeAll(() => {
  if (!globalThis.crypto?.subtle) vi.stubGlobal("crypto", webcrypto);
});

describe("the zitadel preset", () => {
  it("sends exactly the authorize request it always sent", async () => {
    const config = runtimeSettings("studio.example.test", ENV).config.auth;
    if (!config || config.mode === "local") throw new Error("expected an OIDC sign-in");
    const asked: string[] = [];
    const navigated: string[] = [];
    const store = new Map<string, string>();
    const client = createOidcClient({
      config,
      fetch: (async (input: RequestInfo | URL) => {
        asked.push(String(input));
        return new Response(JSON.stringify({ authorization_endpoint: `${ISSUER}/oauth/v2/authorize`, token_endpoint: `${ISSUER}/oauth/v2/token` }));
      }) as typeof fetch,
      storage: { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => void store.set(k, v), removeItem: (k) => void store.delete(k) },
      origin: "https://studio.example.test",
      navigate: (url) => navigated.push(url),
    });
    await client.beginLogin("/");
    expect(asked).toEqual([`${ISSUER}/.well-known/openid-configuration`]);
    const url = new URL(navigated[0]);
    expect(`${url.origin}${url.pathname}`).toBe(`${ISSUER}/oauth/v2/authorize`);
    const random = new Set(["state", "nonce", "code_challenge"]);
    expect([...url.searchParams].map(([key, value]) => [key, random.has(key) ? "<random>" : value])).toEqual([
      ["response_type", "code"],
      ["client_id", "studio-client"],
      ["redirect_uri", "https://studio.example.test/auth/callback"],
      ["scope", "openid email profile offline_access urn:zitadel:iam:org:project:id:proj-1:aud urn:zitadel:iam:org:projects:roles urn:zitadel:iam:user:resourceowner"],
      ["state", "<random>"],
      ["nonce", "<random>"],
      ["code_challenge", "<random>"],
      ["code_challenge_method", "S256"],
    ]);
  });
});
