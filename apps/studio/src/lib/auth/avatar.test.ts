import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { loadPicture, pictureFromIdToken, resetPictureForTests } from "./avatar";
import { resetAuthForTests } from "./controller";
import { setTokens } from "./session";

const ISSUER = "https://auth.example.test";
const fetchMock = vi.fn();

const discovery = (over: Record<string, unknown> = {}) =>
  new Response(JSON.stringify({ authorization_endpoint: `${ISSUER}/oauth/v2/authorize`, token_endpoint: `${ISSUER}/oauth/v2/token`, userinfo_endpoint: `${ISSUER}/oidc/v1/userinfo`, ...over }), { status: 200 });

function jwt(claims: Record<string, unknown>): string {
  return `h.${btoa(JSON.stringify(claims))}.s`;
}

beforeEach(() => {
  resetPictureForTests();
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  window.fetch = fetchMock as unknown as typeof window.fetch;
  window.__EAP_RUNTIME_CONFIG__ = { auth: { mode: "oidc", issuer: ISSUER, clientId: "c", scopes: "openid", authorizeParams: {} } };
});
afterEach(() => {
  vi.unstubAllGlobals();
  resetAuthForTests();
  delete window.__EAP_RUNTIME_CONFIG__;
});

describe("pictureFromIdToken", () => {
  test("reads an http(s) picture claim and ignores anything else", () => {
    expect(pictureFromIdToken(jwt({ picture: "https://x.test/a.png" }))).toBe("https://x.test/a.png");
    expect(pictureFromIdToken(jwt({ picture: "javascript:alert(1)" }))).toBeNull();
    expect(pictureFromIdToken(jwt({}))).toBeNull();
    expect(pictureFromIdToken("garbage")).toBeNull();
    expect(pictureFromIdToken(undefined)).toBeNull();
  });
});

describe("loadPicture", () => {
  test("a picture on another origin is used as is, with no request", async () => {
    setTokens({ accessToken: "a", idToken: jwt({ picture: "https://cdn.test/me.png" }), expiresAt: Date.now() + 1000 });
    expect(await loadPicture()).toBe("https://cdn.test/me.png");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  test("without the claim it asks the userinfo endpoint discovery names, with the bearer; an issuer-origin image is fetched with the bearer into a blob URL, once per session", async () => {
    setTokens({ accessToken: "tok", expiresAt: Date.now() + 1000 });
    URL.createObjectURL = vi.fn(() => "blob:avatar");
    fetchMock.mockImplementation((url: string) =>
      Promise.resolve(
        url.endsWith("/.well-known/openid-configuration")
          ? discovery()
          : url.endsWith("/oidc/v1/userinfo")
          ? new Response(JSON.stringify({ picture: `${ISSUER}/assets/v1/me.png` }), { status: 200 })
          : ({ ok: true, blob: async () => ({ type: "image/png" }) } as unknown as Response),
      ),
    );
    expect(await loadPicture()).toBe("blob:avatar");
    expect(await loadPicture()).toBe("blob:avatar");
    expect(fetchMock.mock.calls.map(([url]) => String(url))).toEqual([
      `${ISSUER}/.well-known/openid-configuration`, `${ISSUER}/oidc/v1/userinfo`, `${ISSUER}/assets/v1/me.png`,
    ]);
    const [, init] = fetchMock.mock.calls[1];
    expect(init.headers.Authorization).toBe("Bearer tok");
  });

  test("a refused userinfo, a network error or a non-image is no picture", async () => {
    setTokens({ accessToken: "tok", expiresAt: Date.now() + 1000 });
    fetchMock.mockImplementation(async (url: string) => (url.includes("/.well-known/") ? discovery() : new Response("no", { status: 403 })));
    expect(await loadPicture()).toBeNull();
    resetPictureForTests();
    fetchMock.mockRejectedValue(new TypeError("cors"));
    expect(await loadPicture()).toBeNull();
  });

  test("an identity provider with no userinfo endpoint has no picture", async () => {
    setTokens({ accessToken: "tok", expiresAt: Date.now() + 1000 });
    fetchMock.mockImplementation(async () => discovery({ userinfo_endpoint: undefined }));
    expect(await loadPicture()).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  test("outside an OIDC session there is nothing to ask", async () => {
    delete window.__EAP_RUNTIME_CONFIG__;
    expect(await loadPicture()).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
