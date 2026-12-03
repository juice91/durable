// The sign-in gate with a generic issuer (EAP_STUDIO_AUTH=oidc), end to end against the in-process provider: redirect with
// the configured scopes, audience and extra parameters, the callback, the refresh, and sign-out.
import { webcrypto } from "node:crypto";
import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthGate } from "@/components/auth/AuthGate";
import { startTestProvider, type TestProvider } from "@/test/oidcProvider";
import { runtimeSettings } from "../runtimeConfigScript";
import { oidc, resetAuthForTests, signOut } from "./controller";
import { getTokens, setTokens } from "./session";

const router = { replace: vi.fn(), push: vi.fn() };
let pathname = "/agents";
vi.mock("next/navigation", () => ({ usePathname: () => pathname, useRouter: () => router }));

let provider: TestProvider;
const realFetch = globalThis.fetch;
const assign = vi.fn();
const ORIGIN = "https://studio.example.test";

function at(path: string, search = "") {
  pathname = path;
  Object.defineProperty(window, "location", { configurable: true, value: { ...window.location, origin: ORIGIN, pathname: path, search, hash: "", hostname: "studio.example.test", assign } });
}

beforeAll(async () => {
  if (!globalThis.crypto?.subtle) vi.stubGlobal("crypto", webcrypto);
  provider = await startTestProvider();
});
afterAll(async () => {
  vi.unstubAllGlobals();
  await provider.close();
});
beforeEach(() => {
  resetAuthForTests();
  window.sessionStorage.clear();
  const settings = runtimeSettings("studio.example.test", {
    EAP_STUDIO_AUTH: "oidc", EAP_STUDIO_OIDC_ISSUER: provider.issuer, EAP_STUDIO_OIDC_CLIENT_ID: "studio-client",
    EAP_STUDIO_OIDC_SCOPES: "openid offline_access", EAP_STUDIO_OIDC_AUDIENCE: "platform-api",
    EAP_STUDIO_OIDC_AUTHORIZE_PARAMS: "provider=authkit", NODE_ENV: "production",
  });
  window.__EAP_RUNTIME_CONFIG__ = settings.config;
  window.fetch = realFetch;
  assign.mockReset();
  router.replace.mockReset();
  provider.log.tokenForms.length = 0;
  at("/agents");
});
afterEach(() => {
  cleanup();
  setTokens(null);
  delete window.__EAP_RUNTIME_CONFIG__;
  window.fetch = realFetch;
});

const gate = () => render(<AuthGate enabled><p>the app</p></AuthGate>);

describe("the gate with a generic issuer", () => {
  it("redirects, completes the callback, renews and signs out", async () => {
    gate();
    await waitFor(() => expect(assign).toHaveBeenCalled());
    expect(screen.queryByText("the app")).toBeNull();
    const authorize = new URL(assign.mock.calls[0][0]);
    expect(authorize.searchParams.get("scope")).toBe("openid offline_access");
    expect(authorize.searchParams.get("audience")).toBe("platform-api");
    expect(authorize.searchParams.get("provider")).toBe("authkit");
    expect(authorize.searchParams.get("code_challenge_method")).toBe("S256");
    expect(authorize.searchParams.has("client_secret")).toBe(false);
    cleanup();

    const callback = new URL(await provider.authorize(authorize.toString()));
    at(callback.pathname, callback.search);
    gate();
    expect(await screen.findByText("the app")).toBeInTheDocument();
    expect(router.replace).toHaveBeenCalledWith("/agents");
    const first = getTokens()!.accessToken;
    expect(provider.log.tokenForms[0].has("audience")).toBe(false);

    expect(await oidc()!.renew()).toBe(true);
    expect(getTokens()!.accessToken).not.toBe(first);
    expect(provider.log.tokenForms.at(-1)!.get("grant_type")).toBe("refresh_token");

    assign.mockReset();
    await signOut();
    const end = new URL(assign.mock.calls[0][0]);
    expect(end.pathname).toBe("/oidc/v1/end_session");
    expect(end.searchParams.get("post_logout_redirect_uri")).toBe(`${ORIGIN}/`);
    expect(getTokens()).toBeNull();
  });
});
