"""tests/recovery/old_build.py: an upgrade test is skipped only when a full clone has no such commit."""

from __future__ import annotations

import importlib.util
import io
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("old_build", ROOT / "tests" / "recovery" / "old_build.py")
assert _spec and _spec.loader
old_build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(old_build)


def git(cwd: Path, *args: str) -> str:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def origin(tmp_path: Path) -> tuple[Path, str]:
    """A repository with two commits; returns it and the older one."""
    repo = tmp_path / "origin"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "old.txt").write_text("old\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "old")
    old = git(repo, "rev-parse", "HEAD")
    (repo / "new.txt").write_text("new\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "new")
    return repo, old


def test_a_commit_in_the_history_is_archived(origin: tuple[Path, str]):
    repo, old = origin
    with tarfile.open(fileobj=io.BytesIO(old_build.archive_commit(repo, old))) as tar:
        assert tar.getnames() == ["old.txt"]


def test_a_full_clone_without_the_commit_skips_and_says_why(origin: tuple[Path, str]):
    repo, _ = origin
    with pytest.raises(pytest.skip.Exception, match="not in this repository's history"):
        old_build.archive_commit(repo, "0" * 40)


def test_a_shallow_clone_without_the_commit_fails(origin: tuple[Path, str], tmp_path: Path):
    repo, old = origin
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth", "1", repo.as_uri(), str(shallow))
    with pytest.raises(pytest.fail.Exception, match="fetch the full history"):
        old_build.archive_commit(shallow, old)
