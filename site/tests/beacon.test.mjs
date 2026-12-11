import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { BEACON_SNIPPET, beaconProblems, countBeacons, injectBeacon, injectDir } from "../scripts/beacon.mjs";
import { CF_BEACON_TOKEN } from "../scripts/config.mjs";

function dist(files) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "beacon-"));
  for (const [name, text] of Object.entries(files)) {
    fs.mkdirSync(path.join(dir, path.dirname(name)), { recursive: true });
    fs.writeFileSync(path.join(dir, name), text);
  }
  return dir;
}

test("the snippet is the one Cloudflare gave, with the token from the config", () => {
  assert.equal(
    BEACON_SNIPPET,
    `<!-- Cloudflare Web Analytics --><script type='module' src='https://static.cloudflareinsights.com/beacon.min.js' data-cf-beacon='{"token": "${CF_BEACON_TOKEN}"}'></script><!-- End Cloudflare Web Analytics -->`,
  );
  assert.match(CF_BEACON_TOKEN, /^[0-9a-f]{32}$/);
});

test("the snippet goes before the last </body>, once, however often it is injected", () => {
  const page = '<html><body><p>a "</body>" in text</p><script>x</script></BODY></html>';
  const once = injectBeacon(page);
  assert.equal(once.indexOf(BEACON_SNIPPET) + BEACON_SNIPPET.length, once.lastIndexOf("</BODY>"));
  assert.equal(countBeacons(once), 1);
  assert.equal(injectBeacon(once), once);
});

test("a page without </body> cannot be injected", () => {
  assert.throws(() => injectBeacon("<title>Redirecting</title>"), /no <\/body>/);
});

test("the check names pages without the beacon and pages with it twice", () => {
  const good = injectBeacon("<body></body>");
  const dir = dist({ "index.html": good, "docs/a/index.html": "<body></body>", "slides/index.html": good.replace("</body>", `${BEACON_SNIPPET}</body>`), "style.css": "" });
  const problems = beaconProblems(dir).join("\n");
  assert.match(problems, /docs\/a\/index\.html: .* 0 times/);
  assert.match(problems, /slides\/index\.html: .* 2 times/);
  assert.doesNotMatch(problems, /^index\.html/m);
  assert.equal(injectDir(dir) >= 1, true);
});

test("an injected directory passes the check, the slides included", () => {
  const dir = dist({ "index.html": "<body></body>", "docs/index.html": "<html><body></body></html>", "slides/index.html": "<body><script src=slides.js></script></body>" });
  assert.equal(injectDir(dir), 3);
  assert.deepEqual(beaconProblems(dir), []);
  assert.equal(injectDir(dir), 0);
});

test("a directory with no HTML fails the check", () => {
  assert.equal(beaconProblems(dist({ "a.css": "" })).length, 1);
});

test("the link check lets the beacon script through and nothing else from another origin", async () => {
  const { check } = await import("../scripts/check-links.mjs");
  const page = (src) => `<body><script type='module' src='${src}'></script></body>`;
  const ok = dist({ "index.html": injectBeacon("<body></body>"), "docs/index.html": "" });
  assert.deepEqual(check(ok, "/durable").problems, []);
  const bad = dist({ "index.html": page("https://static.cloudflareinsights.com/other.js"), "docs/index.html": "" });
  assert.match(check(bad, "/durable").problems.join("\n"), /from another origin/);
});
