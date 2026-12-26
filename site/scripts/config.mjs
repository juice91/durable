// Where the site is published and where its source lives. A custom domain needs no code change: the Pages workflow
// passes SITE_URL and SITE_BASE from the repository's Pages settings.
export const SITE_URL = process.env.SITE_URL || "https://juice91.github.io";

/** "/durable" for a project site, "" at the root of a domain. */
export function normalizeBase(value) {
  const trimmed = String(value ?? "/durable").replace(/^\/+|\/+$/g, "");
  return trimmed ? `/${trimmed}` : "";
}

export const BASE = normalizeBase(process.env.SITE_BASE);
export const REPO_URL = "https://github.com/juice91/durable";

// Cloudflare Web Analytics. The token comes from the CF_BEACON_TOKEN environment variable (the publishing repository's
// Actions variable of the same name), never from the source: a clone or a fork that publishes the site has no token and
// publishes no beacon. The token is public in the built pages; it identifies the site, it does not authorise anything.
// scripts/beacon.mjs puts the snippet into every built page when there is a token.

/** The token, trimmed; "" when unset. A value that is not 32 lower-case hex digits fails the build (the value is not printed). */
export function parseBeaconToken(value) {
  const token = String(value ?? "").trim();
  if (token && !/^[0-9a-f]{32}$/.test(token)) throw new Error("CF_BEACON_TOKEN must be 32 lower-case hexadecimal digits (or unset for no analytics beacon)");
  return token;
}

export const CF_BEACON_TOKEN = parseBeaconToken(process.env.CF_BEACON_TOKEN);
export const CF_BEACON_SRC = "https://static.cloudflareinsights.com/beacon.min.js";
