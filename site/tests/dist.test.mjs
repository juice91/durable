// Checks what the build wrote to dist/. `pnpm test` runs before the build, so without dist/ these are skipped; build-pages.sh
// runs this file again after the build with SITE_REQUIRE_DIST=1, and then a missing dist/ is a failure.
import assert from "node:assert/strict";
import fs from "node:fs";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { beaconProblems, htmlFiles } from "../scripts/beacon.mjs";
import { readRelease } from "../scripts/changelog.mjs";
import { BASE, SITE_URL } from "../scripts/config.mjs";
import { sitemapUrl } from "../scripts/seo.mjs";

const dist = fileURLToPath(new URL("../dist", import.meta.url));
const present = fs.existsSync(dist);
const skip = !present && !process.env.SITE_REQUIRE_DIST && "no dist/: run the build first";

test("every built HTML page carries the analytics beacon exactly once, or none does without CF_BEACON_TOKEN", { skip }, () => {
  assert.ok(present, "dist/ is missing");
  assert.ok(htmlFiles(dist).length > 10, "suspiciously few pages");
  assert.deepEqual(beaconProblems(dist), []);
});

test("the build publishes robots.txt and a sitemap at the site's address", { skip }, () => {
  const robots = fs.readFileSync(`${dist}/robots.txt`, "utf8");
  assert.ok(robots.includes(`Sitemap: ${sitemapUrl(SITE_URL, BASE)}\n`), robots);
  const index = fs.readFileSync(`${dist}/sitemap-index.xml`, "utf8");
  for (const [, loc] of index.matchAll(/<loc>([^<]+)<\/loc>/g)) {
    assert.ok(loc.startsWith(`${SITE_URL}${BASE}/`), loc);
    assert.ok(fs.existsSync(`${dist}/${loc.slice(`${SITE_URL}${BASE}/`.length)}`), `${loc} is not in dist/`);
  }
});

test("the landing and documentation pages show the newest release, linked to its notes", { skip }, () => {
  const { version, date } = readRelease(fileURLToPath(new URL("../../CHANGELOG.md", import.meta.url)));
  for (const page of ["index.html", "docs/index.html", "docs/comparison/index.html"]) {
    const html = fs.readFileSync(`${dist}/${page}`, "utf8");
    const link = new RegExp(`<a[^>]*href="[^"]*/releases/tag/v${version.replaceAll(".", "\\.")}"[^>]*>([\\s\\S]*?)</a>`).exec(html);
    assert.ok(link, `${page} has no link to the release notes`);
    assert.ok(link[1].includes(version) && link[1].includes(date), `${page}: ${link[1]}`);
  }
});

test("the landing page links the comparison page once", { skip }, () => {
  const html = fs.readFileSync(`${dist}/index.html`, "utf8");
  assert.equal(html.split(`href="${BASE}/docs/comparison/"`).length - 1, 1);
});
