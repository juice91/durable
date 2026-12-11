import assert from "node:assert/strict";
import { test } from "node:test";
import { normalizeBase } from "../scripts/config.mjs";
import { robotsTxt, sitemapUrl } from "../scripts/seo.mjs";

test("robots.txt allows crawling and names the sitemap of the project site", () => {
  const robots = robotsTxt("https://juice91.github.io", normalizeBase("/durable"));
  assert.match(robots, /^User-agent: \*$/m);
  assert.match(robots, /^Allow: \/$/m);
  assert.match(robots, /^Sitemap: https:\/\/juice91\.github\.io\/durable\/sitemap-index\.xml$/m);
});

test("the sitemap address follows the site address and the base path", () => {
  assert.equal(sitemapUrl("https://example.org/", ""), "https://example.org/sitemap-index.xml");
  assert.equal(sitemapUrl("https://example.org", normalizeBase("docs/")), "https://example.org/docs/sitemap-index.xml");
});
