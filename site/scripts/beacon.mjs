// Cloudflare Web Analytics for every page of the built site: the landing page, the documentation and the slide deck
// (which is copied in as it is, so the beacon cannot come from a layout). Run after the build and after the slides are
// copied; running it again changes nothing.
//
// The token is CF_BEACON_TOKEN (see config.mjs). Without it there is no beacon: inject adds nothing and check fails on any
// page that carries one.
//
//   node scripts/beacon.mjs inject dist     put the snippet before </body> of every HTML file
//   node scripts/beacon.mjs check dist      with a token: fail unless every HTML file carries it exactly once;
//                                           without: fail if any HTML file carries a beacon
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { CF_BEACON_SRC, CF_BEACON_TOKEN } from "./config.mjs";

export const beaconSnippet = (token) => `<!-- Cloudflare Web Analytics --><script type='module' src='${CF_BEACON_SRC}' data-cf-beacon='{"token": "${token}"}'></script><!-- End Cloudflare Web Analytics -->`;

/** How many times a page loads the beacon script, in whatever form. */
export function countBeacons(html) {
  return html.split(CF_BEACON_SRC).length - 1;
}

/** Puts the snippet before the last </body>; a page that already has it is returned unchanged. */
export function injectBeacon(html, token = CF_BEACON_TOKEN) {
  if (!token || countBeacons(html) > 0) return html;
  const at = html.toLowerCase().lastIndexOf("</body>");
  if (at < 0) throw new Error("no </body> to put the analytics snippet before");
  return html.slice(0, at) + beaconSnippet(token) + html.slice(at);
}

export function htmlFiles(dir) {
  return fs
    .readdirSync(dir, { withFileTypes: true })
    .flatMap((entry) => (entry.isDirectory() ? htmlFiles(path.join(dir, entry.name)) : /\.html?$/i.test(entry.name) ? [path.join(dir, entry.name)] : []));
}

/** @returns {number} how many files were changed */
export function injectDir(dir, token = CF_BEACON_TOKEN) {
  let changed = 0;
  for (const file of htmlFiles(dir)) {
    const before = fs.readFileSync(file, "utf8");
    let after;
    try {
      after = injectBeacon(before, token);
    } catch (error) {
      throw new Error(`${path.relative(dir, file)}: ${error.message}`);
    }
    if (after !== before) {
      fs.writeFileSync(file, after);
      changed++;
    }
  }
  return changed;
}

/** One problem per HTML file that lacks the snippet or carries it more than once. */
export function beaconProblems(dir, token = CF_BEACON_TOKEN) {
  const files = htmlFiles(dir);
  const problems = files.flatMap((file) => {
    const html = fs.readFileSync(file, "utf8");
    const n = countBeacons(html);
    const name = path.relative(dir, file).split(path.sep).join("/");
    if (!token) return n ? [`${name}: the analytics beacon is there ${n} times, but CF_BEACON_TOKEN is not set: no page may carry it`] : [];
    if (n !== 1) return [`${name}: the analytics beacon is there ${n} times, it must be there once`];
    const snippetAt = html.indexOf(beaconSnippet(token));
    if (snippetAt < 0 || snippetAt > html.toLowerCase().lastIndexOf("</body>")) return [`${name}: the analytics snippet is not the exact snippet before </body>`];
    return [];
  });
  if (!files.length) problems.push(`${dir} has no HTML files`);
  return problems;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [command, dir = "dist"] = process.argv.slice(2);
  const target = path.resolve(dir);
  if (command === "inject") {
    if (!CF_BEACON_TOKEN) console.log("analytics beacon: off, CF_BEACON_TOKEN is not set");
    else console.log(`analytics beacon: added to ${injectDir(target)} of ${htmlFiles(target).length} HTML files`);
  } else if (command === "check") {
    const problems = beaconProblems(target);
    for (const problem of problems) console.error(problem);
    console.log(`analytics beacon: ${htmlFiles(target).length} HTML files, ${problems.length} problem(s)`);
    process.exit(problems.length ? 1 : 0);
  } else {
    console.error("usage: node scripts/beacon.mjs inject|check <dist>");
    process.exit(2);
  }
}
