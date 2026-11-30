"""scripts/ci/shard.py: the nightly splits a test directory into shards that together run every file once."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "shard.py"


def _shard(directory: Path, index: int, total: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--index", str(index), "--total", str(total), str(directory)],
        capture_output=True, text=True, timeout=60,
    )


def _files(directory: Path, index: int, total: int) -> list[str]:
    result = _shard(directory, index, total)
    assert result.returncode == 0, result.stderr
    return result.stdout.split()


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for name in ("test_a.py", "test_b.py", "test_c.py", "nested/test_d.py", "e_test.py", "conftest.py", "helpers.py"):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("")
    return tmp_path


@pytest.mark.parametrize("total", [1, 2, 3, 7])
def test_every_test_file_is_in_exactly_one_shard(tree: Path, total: int):
    found = [name for index in range(1, total + 1) for name in _files_or_empty(tree, index, total)]
    expected = [str(tree / n) for n in ("e_test.py", "nested/test_d.py", "test_a.py", "test_b.py", "test_c.py")]
    assert sorted(found) == sorted(expected)


def _files_or_empty(tree: Path, index: int, total: int) -> list[str]:
    result = _shard(tree, index, total)
    # A shard with no file is an error: `pytest` with no path would run the whole repository.
    if result.returncode:
        assert "no test file" in result.stderr
        return []
    return result.stdout.split()


def test_shards_take_files_in_turn_so_neighbours_are_spread(tree: Path):
    assert _files(tree, 1, 2) == [str(tree / n) for n in ("e_test.py", "test_a.py", "test_c.py")]
    assert _files(tree, 2, 2) == [str(tree / n) for n in ("nested/test_d.py", "test_b.py")]


@pytest.mark.parametrize(("index", "total"), [(0, 2), (3, 2), (1, 0)])
def test_a_shard_outside_the_range_is_refused(tree: Path, index: int, total: int):
    assert _shard(tree, index, total).returncode != 0


def test_the_worker_suite_shards_cover_the_real_directory():
    directory = ROOT / "apps" / "worker" / "worker_tests"
    first, second = _files(directory, 1, 2), _files(directory, 2, 2)
    assert not set(first) & set(second)
    assert set(first) | set(second) == {str(p) for p in directory.rglob("test_*.py")}
