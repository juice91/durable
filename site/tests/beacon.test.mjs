import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { beaconProblems, beaconSnippet, countBeacons, injectBeacon, injectDir } from "../scripts/beacon.mjs";
import { parseBeaconToken } from "../scripts/config.mjs";

// An obviously fake token; the real one is a repository variable and is not in the source.
const TOKEN = "0123456789abcdef0123456789abcdef";
const BEACON_SNIPPET = beaconSnippet(TOKEN);

function dist(files) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "beacon-"));
  for (const [name, text] of Object.entries(files)) {
    fs.mkdirSync(path.join(dir, path.dirname(name)), { recursive: true });
    fs.writeFileSync(path.join(dir, name), text);
  }
  return dir;
}

test("the snippet is the one Cloudflare gave, with the token it is given", () => {
  assert.equal(
    BEACON_SNIPPET,
    `<!-- Cloudflare Web Analytics --><script type='module' src='https://static.cloudflareinsights.com/beacon.min.js' data-cf-beacon='{"token": "${TOKEN}"}'></script><!-- End Cloudflare Web Analytics -->`,
  );
});

test("the token is trimmed, may be unset, and a malformed one fails without being printed", () => {
  assert.equal(parseBeaconToken(undefined), "");
  assert.equal(parseBeaconToken(""), "");
  assert.equal(parseBeaconToken(`  ${TOKEN}\n`), TOKEN);
  for (const bad of ["abc", TOKEN.toUpperCase(), `${TOKEN}0`, "g".repeat(32)]) {
    assert.throws(() => parseBeaconToken(bad), (error) => /CF_BEACON_TOKEN/.test(error.message) && !error.message.includes(bad));
  }
});

test("the snippet goes before the last </body>, once, however often it is injected", () => {
  const page = '<html><body><p>a "</body>" in text</p><script>x</script></BODY></html>';
  const once = injectBeacon(page, TOKEN);
  assert.equal(once.indexOf(BEACON_SNIPPET) + BEACON_SNIPPET.length, once.lastIndexOf("</BODY>"));
  assert.equal(countBeacons(once), 1);
  assert.equal(injectBeacon(once, TOKEN), once);
});

test("a page without </body> cannot be injected", () => {
  assert.throws(() => injectBeacon("<title>Redirecting</title>", TOKEN), /no <\/body>/);
});

test("the check names pages without the beacon and pages with it twice", () => {
  const good = injectBeacon("<body></body>", TOKEN);
  const dir = dist({ "index.html": good, "docs/a/index.html": "<body></body>", "slides/index.html": good.replace("</body>", `${BEACON_SNIPPET}</body>`), "style.css": "" });
  const problems = beaconProblems(dir, TOKEN).join("\n");
  assert.match(problems, /docs\/a\/index\.html: .* 0 times/);
  assert.match(problems, /slides\/index\.html: .* 2 times/);
  assert.doesNotMatch(problems, /^index\.html/m);
  assert.equal(injectDir(dir, TOKEN) >= 1, true);
});

test("an injected directory passes the check, the slides included", () => {
  const dir = dist({ "index.html": "<body></body>", "docs/index.html": "<html><body></body></html>", "slides/index.html": "<body><script src=slides.js></script></body>" });
  assert.equal(injectDir(dir, TOKEN), 3);
  assert.deepEqual(beaconProblems(dir, TOKEN), []);
  assert.equal(injectDir(dir, TOKEN), 0);
});

test("a directory with no HTML fails the check", () => {
  assert.equal(beaconProblems(dist({ "a.css": "" }), TOKEN).length, 1);
});

test("without a token nothing is injected and the check allows no beacon at all", () => {
  const page = "<body></body>";
  assert.equal(injectBeacon(page, ""), page);
  const dir = dist({ "index.html": page, "docs/index.html": "<html><body></body></html>" });
  assert.equal(injectDir(dir, ""), 0);
  assert.deepEqual(beaconProblems(dir, ""), []);
  const withBeacon = dist({ "index.html": page, "docs/a/index.html": injectBeacon(page, TOKEN) });
  assert.match(beaconProblems(withBeacon, "").join("\n"), /docs\/a\/index\.html: .*CF_BEACON_TOKEN is not set/);
  assert.equal(beaconProblems(withBeacon, "").length, 1);
});

test("the link check lets the beacon script through and nothing else from another origin", async () => {
  const { check } = await import("../scripts/check-links.mjs");
  const page = (src) => `<body><script type='module' src='${src}'></script></body>`;
  const ok = dist({ "index.html": injectBeacon("<body></body>", TOKEN), "docs/index.html": "" });
  assert.deepEqual(check(ok, "/durable").problems, []);
  const none = dist({ "index.html": "<body></body>", "docs/index.html": "" });
  assert.deepEqual(check(none, "/durable").problems, []);
  const bad = dist({ "index.html": page("https://static.cloudflareinsights.com/other.js"), "docs/index.html": "" });
  assert.match(check(bad, "/durable").problems.join("\n"), /from another origin/);
});
