import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { latestRelease, readRelease } from "../scripts/changelog.mjs";

test("the newest released heading is read and [Unreleased] is passed over", () => {
  const changelog = "# Changelog\n\n## [Unreleased]\n\n- not yet\n\n## [1.10.0] - 2026-02-01\n\n## [1.9.2] - 2026-01-01\n";
  assert.deepEqual(latestRelease(changelog), { version: "1.10.0", date: "2026-02-01" });
});

test("Windows line endings and a pre-release version are read", () => {
  assert.deepEqual(latestRelease("## [2.0.0-rc.1] - 2026-03-04\r\n"), { version: "2.0.0-rc.1", date: "2026-03-04" });
});

test("a changelog without a released heading fails with a message that says what is missing", () => {
  for (const changelog of ["", "## [Unreleased]\n", "## [1.0.0]\n", "text ## [1.0.0] - 2026-01-01\n"]) {
    assert.throws(() => latestRelease(changelog), /CHANGELOG\.md has no released heading/);
  }
});

test("the repository's changelog has a release", () => {
  const release = readRelease(fileURLToPath(new URL("../../CHANGELOG.md", import.meta.url)));
  assert.match(release.version, /^\d+\.\d+\.\d+/);
});
