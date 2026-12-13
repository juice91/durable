"""The sources of an older commit, for the tests that upgrade from a previous build.

A repository whose history starts after that commit cannot make the older build, so the test is skipped
there. A shallow clone only lacks the commit for now, so the test fails: CI must never skip the upgrade
tests because of how it checked the repository out.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


def archive_commit(repo: Path, commit: str) -> bytes:
    """`git archive <commit>` of `repo`, as a tar stream."""

    def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["git", *args], cwd=repo, check=check, capture_output=True)

    if git("cat-file", "-e", f"{commit}^{{commit}}", check=False).returncode != 0:
        if git("rev-parse", "--is-shallow-repository").stdout.strip() != b"false":
            pytest.fail(f"commit {commit} is missing from this shallow clone; fetch the full history "
                        "(git fetch --unshallow, or fetch-depth: 0 in CI)", pytrace=False)
        pytest.skip(f"commit {commit} is not in this repository's history, so the older build cannot be made")
    return git("archive", commit).stdout
