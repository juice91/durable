// How Studio signs people in, chosen at RUNTIME by the Studio server (EAP_STUDIO_AUTH=local|oidc|zitadel|access).
//
// - `local`: the deployment's one built-in admin account (the `localadmin` plug-in): Studio shows the first-run setup
//   page while there is no admin, else asks for the username and password; the API issues the tokens, which live in
//   memory only (docs/admin-account.md). An API without the plug-in shows "No sign-in method is configured".
// - `oidc`: Studio runs the OpenID Connect authorization-code + PKCE flow against `EAP_STUDIO_OIDC_ISSUER` and sends
//   `Authorization: Bearer <access token>`; the tokens live in memory only. The API needs the identity plug-in that
//   accepts those tokens.
// - `zitadel`: a preset of `oidc` for ZITADEL, from `EAP_STUDIO_ZITADEL_*`: the same flow, with ZITADEL's scopes.
// - `access`: Cloudflare Access in front of Studio. The browser sends no Authorization header; Access adds a JWT and the
//   API identifies the user (the `cfaccess` plug-in; lib/credentials.ts).
//
// A mode that cannot work (unset, unknown, or missing its settings) shows "No sign-in method is configured"; nothing
// falls back to another mode. A loopback page the server gives a dev bearer uses it; the server gives one only when no
// mode is set at all (a dev-mode deployment without sign-in), so with any mode it signs in like any other page.

export interface OidcAuthConfig {
  mode: "oidc";
  issuer: string;
  clientId: string;
  /** Space separated, as the authorize request sends them. */
  scopes: string;
  /** Extra parameters of the authorize request. They never replace one the flow itself sets. */
  authorizeParams: Record<string, string>;
  /** The `audience` of the authorize request, for an identity provider that needs one to issue the API's token. */
  audience?: string;
}

export interface LocalAuthConfig {
  mode: "local";
}

export type StudioAuthConfig = OidcAuthConfig | LocalAuthConfig;

export interface AuthEnv {
  EAP_STUDIO_AUTH?: string;
  EAP_STUDIO_OIDC_ISSUER?: string;
  EAP_STUDIO_OIDC_CLIENT_ID?: string;
  EAP_STUDIO_OIDC_SCOPES?: string;
  EAP_STUDIO_OIDC_AUTHORIZE_PARAMS?: string;
  EAP_STUDIO_OIDC_AUDIENCE?: string;
  EAP_STUDIO_ZITADEL_ISSUER?: string;
  EAP_STUDIO_ZITADEL_CLIENT_ID?: string;
  EAP_STUDIO_ZITADEL_PROJECT_ID?: string;
  /** Local development only: the dev token a non-production build sends (lib/credentials.ts). */
  NODE_ENV?: string;
  NEXT_PUBLIC_EAP_DEV_TOKEN?: string;
}

export const DEFAULT_ISSUER = "https://auth.example-org.ai";

export const DEFAULT_SCOPES = "openid email profile offline_access";
/** What the flow sets itself (`audience` has its own setting). */
const FLOW_PARAMS = ["response_type", "client_id", "redirect_uri", "scope", "state", "nonce", "code_challenge", "code_challenge_method", "audience"];

/**
 * - `none-needed`: Studio signs nobody in (the loopback dev bearer, `access` mode, a development token).
 * - `oidc` / `local`: Studio signs the person in with `config`.
 * - `unavailable`: nothing can sign anyone in here.
 */
export type SignIn =
  | { signIn: "none-needed" }
  | { signIn: "oidc"; config: OidcAuthConfig }
  | { signIn: "local"; config: LocalAuthConfig }
  | { signIn: "unavailable" };

export interface RequestFacts {
  /** The loopback page that gets the dev bearer. */
  loopbackBearer: boolean;
}

/** How this request signs in. `onProblem` gets, for the server log, why nothing can (setting names only). */
export function resolveSignIn(env: AuthEnv, facts: RequestFacts, onProblem?: (problem: string) => void): SignIn {
  if (facts.loopbackBearer) return { signIn: "none-needed" }; // a dev-mode loopback page: the dev bearer
  const mode = (env.EAP_STUDIO_AUTH ?? "").trim().toLowerCase();
  if (!mode && env.NODE_ENV !== "production" && env.NEXT_PUBLIC_EAP_DEV_TOKEN) return { signIn: "none-needed" };
  const unavailable = (problem: string): SignIn => {
    onProblem?.(problem);
    return { signIn: "unavailable" };
  };
  if (mode === "access") return { signIn: "none-needed" };
  if (mode === "local") return { signIn: "local", config: { mode: "local" } };
  if (mode === "oidc") return genericOidc(env, unavailable);
  if (mode === "zitadel") return zitadelPreset(env, unavailable);
  return unavailable("EAP_STUDIO_AUTH must be set to local, oidc, zitadel or access");
}

function issuerUrl(value: string): string {
  return value.trim().replace(/\/+$/, "");
}

function isWebUrl(value: string): boolean {
  return /^https?:\/\//.test(value);
}

function genericOidc(env: AuthEnv, unavailable: (problem: string) => SignIn): SignIn {
  const issuer = issuerUrl(env.EAP_STUDIO_OIDC_ISSUER ?? "");
  const clientId = (env.EAP_STUDIO_OIDC_CLIENT_ID ?? "").trim();
  const missing = [clientId ? "" : "EAP_STUDIO_OIDC_CLIENT_ID", isWebUrl(issuer) ? "" : "EAP_STUDIO_OIDC_ISSUER"].filter(Boolean);
  if (missing.length > 0) return unavailable(`EAP_STUDIO_AUTH=oidc needs ${missing.join(", ")}`);
  const scopes = (env.EAP_STUDIO_OIDC_SCOPES ?? "").trim().split(/\s+/).filter(Boolean).join(" ") || DEFAULT_SCOPES;
  const authorizeParams = Object.fromEntries(new URLSearchParams((env.EAP_STUDIO_OIDC_AUTHORIZE_PARAMS ?? "").trim()));
  const replaced = Object.keys(authorizeParams).filter((name) => FLOW_PARAMS.includes(name));
  if (replaced.length > 0) return unavailable(`EAP_STUDIO_OIDC_AUTHORIZE_PARAMS may not set ${replaced.join(", ")}`);
  const audience = (env.EAP_STUDIO_OIDC_AUDIENCE ?? "").trim();
  return { signIn: "oidc", config: { mode: "oidc", issuer, clientId, scopes, authorizeParams, ...(audience ? { audience } : {}) } };
}

function zitadelPreset(env: AuthEnv, unavailable: (problem: string) => SignIn): SignIn {
  const issuer = issuerUrl(env.EAP_STUDIO_ZITADEL_ISSUER ?? DEFAULT_ISSUER);
  const clientId = (env.EAP_STUDIO_ZITADEL_CLIENT_ID ?? "").trim();
  const projectId = (env.EAP_STUDIO_ZITADEL_PROJECT_ID ?? "").trim();
  const missing = [
    clientId ? "" : "EAP_STUDIO_ZITADEL_CLIENT_ID",
    projectId ? "" : "EAP_STUDIO_ZITADEL_PROJECT_ID",
    isWebUrl(issuer) ? "" : "EAP_STUDIO_ZITADEL_ISSUER",
  ].filter(Boolean);
  if (missing.length > 0) return unavailable(`EAP_STUDIO_AUTH=zitadel needs ${missing.join(", ")}`);
  return { signIn: "oidc", config: { mode: "oidc", issuer, clientId, scopes: scopesFor(projectId), authorizeParams: {} } };
}

/** ZITADEL's scopes: the identity, a refresh token, the project in `aud`, the roles and the org. */
export function scopesFor(projectId: string): string {
  return [
    DEFAULT_SCOPES,
    `urn:zitadel:iam:org:project:id:${projectId}:aud`,
    "urn:zitadel:iam:org:projects:roles",
    "urn:zitadel:iam:user:resourceowner",
  ].join(" ");
}
