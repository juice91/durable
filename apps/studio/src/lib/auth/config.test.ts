// How EAP_STUDIO_AUTH and its settings become a sign-in: the generic `oidc` mode, `zitadel` as a preset of it, `local`,
// `access`, and everything that cannot work.
import { describe, expect, it } from "vitest";
import { runtimeSettings } from "../runtimeConfigScript";
import { resolveSignIn, type AuthEnv } from "./config";

const FACTS = { loopbackBearer: false };
const OIDC: AuthEnv = {
  EAP_STUDIO_AUTH: "oidc", EAP_STUDIO_OIDC_ISSUER: "https://id.example.test/", EAP_STUDIO_OIDC_CLIENT_ID: "studio", NODE_ENV: "production",
};

function resolve(env: AuthEnv) {
  const problems: string[] = [];
  return { result: resolveSignIn(env, FACTS, (p) => problems.push(p)), problems };
}

describe("oidc", () => {
  it("needs only an issuer and a client id, and asks for the standard scopes", () => {
    expect(resolve(OIDC).result).toEqual({
      signIn: "oidc",
      config: { mode: "oidc", issuer: "https://id.example.test", clientId: "studio", scopes: "openid email profile offline_access", authorizeParams: {} },
    });
  });

  it("takes scopes, extra authorize parameters and an audience", () => {
    const { result } = resolve({
      ...OIDC, EAP_STUDIO_OIDC_SCOPES: " openid  offline_access ", EAP_STUDIO_OIDC_AUTHORIZE_PARAMS: "provider=authkit&prompt=login",
      EAP_STUDIO_OIDC_AUDIENCE: "https://api.example.test",
    });
    expect(result).toMatchObject({
      config: { scopes: "openid offline_access", authorizeParams: { provider: "authkit", prompt: "login" }, audience: "https://api.example.test" },
    });
  });

  it.each(["state", "redirect_uri", "client_id", "scope", "response_type", "nonce", "code_challenge", "code_challenge_method", "audience"])(
    "refuses an extra authorize parameter that would replace %s",
    (name) => {
      const { result, problems } = resolve({ ...OIDC, EAP_STUDIO_OIDC_AUTHORIZE_PARAMS: `${name}=x` });
      expect(result).toEqual({ signIn: "unavailable" });
      expect(problems.join()).toContain("EAP_STUDIO_OIDC_AUTHORIZE_PARAMS");
    },
  );

  it("names what is missing, and has no default issuer", () => {
    const { result, problems } = resolve({ EAP_STUDIO_AUTH: "oidc", NODE_ENV: "production" });
    expect(result).toEqual({ signIn: "unavailable" });
    expect(problems.join()).toContain("EAP_STUDIO_OIDC_CLIENT_ID");
    expect(problems.join()).toContain("EAP_STUDIO_OIDC_ISSUER");
    expect(problems.join()).not.toContain("ZITADEL");
  });

  it("refuses an issuer that is not a URL", () => {
    expect(resolve({ ...OIDC, EAP_STUDIO_OIDC_ISSUER: "id.example.test" }).result).toEqual({ signIn: "unavailable" });
  });

  it("publishes the loopback API URL, as the page sends its token as a bearer", () => {
    const settings = runtimeSettings("127.0.0.1:13000", { ...OIDC, EAP_STUDIO_LOOPBACK_API_URL: "http://127.0.0.1:18000" } as Record<string, string>);
    expect(settings.config.loopbackApiUrl).toBe("http://127.0.0.1:18000");
    expect(settings.signIn).toBe("oidc");
  });
});

describe("zitadel, a preset of oidc", () => {
  const ENV: AuthEnv = {
    EAP_STUDIO_AUTH: "zitadel", EAP_STUDIO_ZITADEL_ISSUER: "https://auth.example.test", EAP_STUDIO_ZITADEL_CLIENT_ID: "c",
    EAP_STUDIO_ZITADEL_PROJECT_ID: "p", NODE_ENV: "production",
  };

  it("becomes an oidc sign-in with the project audience and role scopes", () => {
    expect(resolve(ENV).result).toEqual({
      signIn: "oidc",
      config: {
        mode: "oidc", issuer: "https://auth.example.test", clientId: "c", authorizeParams: {},
        scopes: "openid email profile offline_access urn:zitadel:iam:org:project:id:p:aud urn:zitadel:iam:org:projects:roles urn:zitadel:iam:user:resourceowner",
      },
    });
  });

  it("ignores the generic settings", () => {
    const { result } = resolve({ ...ENV, EAP_STUDIO_OIDC_SCOPES: "openid", EAP_STUDIO_OIDC_AUDIENCE: "x" });
    expect(result).toEqual(resolve(ENV).result);
  });

  it("names its own missing settings", () => {
    const { result, problems } = resolve({ EAP_STUDIO_AUTH: "zitadel", NODE_ENV: "production" });
    expect(result).toEqual({ signIn: "unavailable" });
    expect(problems).toEqual(["EAP_STUDIO_AUTH=zitadel needs EAP_STUDIO_ZITADEL_CLIENT_ID, EAP_STUDIO_ZITADEL_PROJECT_ID"]);
  });
});

describe("the other modes", () => {
  it("local and access are unchanged", () => {
    expect(resolve({ EAP_STUDIO_AUTH: "local" }).result).toEqual({ signIn: "local", config: { mode: "local" } });
    expect(resolve({ EAP_STUDIO_AUTH: "access" }).result).toEqual({ signIn: "none-needed" });
  });

  it.each(["", "saml", "OIDCX"])("%j cannot sign anyone in, and the log names the modes", (mode) => {
    const { result, problems } = resolve({ EAP_STUDIO_AUTH: mode, NODE_ENV: "production" });
    expect(result).toEqual({ signIn: "unavailable" });
    expect(problems).toEqual(["EAP_STUDIO_AUTH must be set to local, oidc, zitadel or access"]);
  });
});
