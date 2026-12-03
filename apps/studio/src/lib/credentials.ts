/**
 * What Studio sends to the API to say who it is. No credential is built into the bundle.
 *
 * - With `EAP_STUDIO_AUTH=access` the browser sends no `Authorization` header on the public host:
 *   the request carries the Cloudflare Access cookie (same origin) and cloudflared adds the signed Access JWT, which
 *   only a single-tenant API that lists the `eap-iam-cfaccess` provider identifies.
 * - With `EAP_STUDIO_AUTH=local` the built-in admin signs in (lib/auth/local.ts) and the page sends its bearer.
 * - On a loopback page (a port-forward at `http://127.0.0.1:13000`) of a dev-mode deployment with NO sign-in mode
 *   (EAP_STUDIO_AUTH unset) the Studio server publishes a dev bearer as a
 *   RUNTIME value (`window.__EAP_RUNTIME_CONFIG__.devBearer`, from EAP_STUDIO_LOOPBACK_DEV_BEARER, only for a request
 *   whose Host is a loopback name) and the API accepts it only from a loopback TCP peer. It is honoured here only
 *   on a loopback page, and never when a sign-in mode is configured (then none is published).
 * - With `EAP_STUDIO_AUTH=oidc` (or its `zitadel` preset) the page signs in through the identity provider (lib/auth) and sends `Bearer <access token>`, on a
 *   loopback page too.
 * - Development and tests (`NODE_ENV !== "production"`) may still set `NEXT_PUBLIC_EAP_DEV_TOKEN`; that branch is
 *   removed from a production build, so the variable can never reach the bundle.
 */

import type { RuntimeConfig } from "./base-url";
import { getAccessToken } from "./auth/session";

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost"]);

/** The runtime dev bearer when the page really is on a loopback origin, else undefined. */
export function runtimeDevBearer(hostname: string | undefined, runtime: RuntimeConfig | undefined): string | undefined {
  const value = runtime?.devBearer;
  // A page with a sign-in configured never uses the dev bearer, whatever else was published to it.
  if (runtime?.auth || runtime?.localSetup) return undefined;
  if (!value || hostname === undefined || !LOOPBACK_HOSTS.has(hostname)) return undefined;
  return value.startsWith("Bearer ") ? value : undefined;
}

/** The `Authorization` value to send, or undefined when the request should carry only the Access cookie. */
export function authorizationValue(): string | undefined {
  if (process.env.NODE_ENV !== "production" && !getAccessToken()) {
    // A signed-in session (a sign-in mode under development) wins over the development token.
    const fromEnv = process.env.NEXT_PUBLIC_EAP_DEV_TOKEN;
    if (fromEnv) return fromEnv;
  }
  if (typeof window === "undefined") return undefined;
  const loopback = runtimeDevBearer(window.location.hostname, window.__EAP_RUNTIME_CONFIG__);
  if (loopback) return loopback;
  // EAP_STUDIO_AUTH=oidc or zitadel: the access token of the signed-in person (memory only; see lib/auth).
  const token = getAccessToken();
  return token ? `Bearer ${token}` : undefined;
}

/** `{ Authorization }` when there is one, else `{}`. */
export function authorizationHeaders(): Record<string, string> {
  const value = authorizationValue();
  return value ? { Authorization: value } : {};
}
