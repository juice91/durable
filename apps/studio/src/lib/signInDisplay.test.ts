// What Studio shows about a sign-in comes from what the API says the identity plug-in declares, never from its name: a
// provider Studio has never heard of reads as well as a shipped one, and one that declares nothing shows its name.
import { afterEach, describe, expect, it } from "vitest";
import { SIGN_IN } from "@/test/signInFixtures";
import { accountLinks, signInMethod } from "./account";
import { resetAuthForTests } from "./auth/controller";
import { canSignOutStudio, providerLabel, type IamMe } from "./iam";
import { isPersonSession } from "./personalApiKeys";

const me = (provider: string, sign_in?: IamMe["sign_in"]): IamMe => ({ subject: "s", email: null, tenant_id: "t", kind: "user", roles: [], provider, sign_in });
const ACME = me("acme-sso", {
  display_name: "Acme", label: "Acme single sign-on", account_url: "https://id.example.test/account", personal_api_keys: true, connected_accounts: true,
});
const signedInStudio = () => {
  window.__EAP_RUNTIME_CONFIG__ = { auth: { mode: "oidc", issuer: "https://id.example.test", clientId: "c", scopes: "openid", authorizeParams: {} } };
};

afterEach(() => {
  resetAuthForTests();
  delete window.__EAP_RUNTIME_CONFIG__;
});

describe("declared sign-in text", () => {
  it("labels a provider Studio does not know", () => {
    signedInStudio();
    expect(providerLabel(ACME)).toBe("Acme");
    expect(signInMethod(ACME)).toBe("Acme single sign-on");
    expect(accountLinks(ACME).map((l) => [l.id, l.href])).toEqual(
      ["manage", "password", "two-factor"].map((id) => [id, "https://id.example.test/account"]),
    );
    expect(isPersonSession(ACME)).toBe(true);
    expect(canSignOutStudio(ACME)).toBe(true);
  });

  it("shows the name of a provider that declares nothing, and offers it nothing", () => {
    const quiet = me("quiet");
    expect([providerLabel(quiet), signInMethod(quiet)]).toEqual(["quiet", "quiet"]);
    expect(accountLinks(quiet)).toEqual([]);
    expect(isPersonSession(quiet)).toBe(false);
    expect(providerLabel(me(""))).toBe("Unknown");
  });

  it("shows each shipped sign-in as before", () => {
    expect(Object.fromEntries(Object.entries(SIGN_IN).map(([name, s]) => [name, [providerLabel(me(name, s)), signInMethod(me(name, s))]]))).toEqual({
      zitadel: ["ZITADEL", "ZITADEL single sign-on"],
      localadmin: ["Built-in admin", "Built-in admin account"],
      "cf-access": ["Access", "Cloudflare Access"],
      "loopback-dev": ["Loopback dev", "Dev bearer (SSH loopback)"],
      "api-key": ["API key", "API key"],
    });
  });

  it("offers account links only where Studio itself signed the person in, and only for a web address", () => {
    expect(accountLinks(ACME)).toEqual([]); // no OIDC sign-in on this page
    signedInStudio();
    expect(accountLinks(me("x", { ...ACME.sign_in!, account_url: "javascript:alert(1)" }))).toEqual([]);
    expect(canSignOutStudio(me("loopback-dev", SIGN_IN["loopback-dev"]))).toBe(true); // the page's own session, whoever it is
    delete window.__EAP_RUNTIME_CONFIG__;
    expect(canSignOutStudio(ACME)).toBe(false);
  });
});
