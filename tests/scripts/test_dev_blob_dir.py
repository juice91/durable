"""The dev stack starts the API in apps/api and the worker in the repository root, so the `fs` blob store needs one
absolute directory: knowledge base originals the API writes are read by the worker."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _blob_dir(env: dict[str, str]) -> str:
    return subprocess.run(
        ["bash", "-c", 'source "$1/scripts/dev-lib.sh"; ensure_env; printf %s "$EAP_BLOB_DIR"', "bash", str(ROOT)],
        env={"PATH": "/usr/bin:/bin", **env}, capture_output=True, text=True, check=True, cwd=ROOT / "apps" / "api",
    ).stdout


def test_the_api_and_the_worker_share_one_blob_directory():
    assert _blob_dir({}) == str(ROOT / ".blobs")


def test_a_chosen_directory_is_kept():
    assert _blob_dir({"EAP_BLOB_DIR": "/srv/blobs"}) == "/srv/blobs"
