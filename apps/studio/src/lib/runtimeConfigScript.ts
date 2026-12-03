import { resolveSignIn, type AuthEnv, type SignIn } from "./auth/config";
import type { RuntimeConfig } from "./base-url";

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "[::1]"]);

/** The hostname of a Host header (no port), lower-cased. */
export function hostName(host: string | null): string {
  const value = (host ?? "").trim().toLowerCase();
  if (value.startsWith("[")) return value.slice(0, value.indexOf("]") + 1);
  return value.split(":")[0];
}

export interface RuntimeSettings {
  config: RuntimeConfig;
  /** What the root layout does: show the app, hold it behind a sign-in, or say there is no way to sign in. */
  signIn: SignIn["signIn"];
  /** The deployment has the built-in admin: /setup creates it. */
  localSetup: boolean;
}

/**
 * Runtime (not build-time) settings for the browser: the loopback API URL of the SSH tunnel, the dev bearer for that same
 * loopback page, and the sign-in settings. Nothing here is in the build, and nothing secret is published (an OIDC public
 * client has no secret).
 *
 * The rule: a configured sign-in mode (EAP_STUDIO_AUTH set to anything: local, oidc, zitadel, access, even a mistyped value)
 * means people sign in, on every host. Then no dev bearer is published (the API refuses it outside dev mode anyway, so
 * publishing it only replaced the sign-in page with a wall of 401s), and the loopback API URL is published only where
 * the sign-in works against that other origin: `oidc` and its `zitadel` preset (the page sends its access token as a
 * bearer, and the API's loopback CORS allows that). `local` and `access` use the same-origin /api rewrite.
 * With no mode set (the dev flow: the operator's SSH tunnel to a dev-mode API) the loopback URL is published as before,
 * and the dev bearer too when EAP_STUDIO_LOOPBACK_DEV_BEARER is set and the request's Host is a loopback name; the
 * browser honours it only on a loopback page (lib/credentials.ts). On that page no sign-in settings are published.
 */
export function runtimeSettings(host: string | null, env: Record<string, string | undefined> = process.env): RuntimeSettings {
  const mode = (env.EAP_STUDIO_AUTH ?? "").trim().toLowerCase();
  const signInConfigured = mode !== "";
  const sendsBearer = mode === "oidc" || mode === "zitadel";
  const loopbackApiUrl = !signInConfigured || sendsBearer ? (env.EAP_STUDIO_LOOPBACK_API_URL ?? "") : "";
  const config: RuntimeConfig = { loopbackApiUrl };
  const bearer = env.EAP_STUDIO_LOOPBACK_DEV_BEARER;
  const loopbackBearer = !signInConfigured && Boolean(bearer) && LOOPBACK_HOSTS.has(hostName(host));
  if (bearer && loopbackBearer) config.devBearer = bearer;
  const resolved = resolveSignIn(env as AuthEnv, { loopbackBearer }, (problem) =>
    console.warn(`No sign-in method is configured: ${problem}`),
  );
  if (resolved.signIn === "oidc" || resolved.signIn === "local") config.auth = resolved.config;
  const localSetup = mode === "local";
  if (localSetup) config.localSetup = true;
  return { config, signIn: resolved.signIn, localSetup };
}

/** The inline script: JSON in a script element, with `<` escaped so a value can never close the tag. */
export function runtimeConfigScript(config: RuntimeConfig): string {
  return `window.__EAP_RUNTIME_CONFIG__=${JSON.stringify(config).replace(/</g, "\\u003c")};`;
}
