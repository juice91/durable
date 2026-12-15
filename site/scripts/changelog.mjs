// The current release, read at build time from the repository's CHANGELOG.md, so a release needs no edit to the site.
import fs from "node:fs";
import path from "node:path";

const RELEASED = /^## \[(\d+\.\d+\.\d+[^\]\s]*)\] - (\d{4}-\d{2}-\d{2})\s*$/m;

/** The newest released heading (the changelog lists newest first). `[Unreleased]` has no version and is passed over. */
export function latestRelease(changelog) {
  const found = RELEASED.exec(changelog);
  if (!found) {
    throw new Error('CHANGELOG.md has no released heading such as "## [1.2.3] - 2026-01-31"; the site shows the newest release');
  }
  return { version: found[1], date: found[2] };
}

/** Astro builds from site/, one level below the changelog. */
export function readRelease(file = path.resolve(process.cwd(), "../CHANGELOG.md")) {
  return latestRelease(fs.readFileSync(file, "utf8"));
}
