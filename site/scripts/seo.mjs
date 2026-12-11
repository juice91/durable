import { BASE, SITE_URL } from "./config.mjs";

/** Where Starlight's sitemap integration writes the sitemap index: the site's address plus its base path. */
export function sitemapUrl(siteUrl = SITE_URL, base = BASE) {
  return `${siteUrl.replace(/\/+$/, "")}${base}/sitemap-index.xml`;
}

export function robotsTxt(siteUrl = SITE_URL, base = BASE) {
  return `User-agent: *\nAllow: /\n\nSitemap: ${sitemapUrl(siteUrl, base)}\n`;
}
