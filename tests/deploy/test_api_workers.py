"""The `api` command of the Python image: several uvicorn processes, told when their server started. Runs the real
entrypoint with stand-ins for `python` and `uvicorn` on PATH; no Docker."""

from __future__ import annotations

import os
import stat
import subprocess
import time
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[2] / "deploy" / "docker" / "python-entrypoint.sh"


def _stub(directory: Path, name: str, script: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _run(tmp_path: Path, *, workers: str, **settings: str) -> subprocess.CompletedProcess[str]:
    _stub(tmp_path, "python", workers)
    _stub(tmp_path, "uvicorn", 'printf "%s\\n" "$@"; printf "started=%s\\n" "$EAP_SERVER_STARTED_AT"; echo "limits=${EAP_RATE_LIMIT_BACKEND:-unset}"')
    env = {"PATH": f"{tmp_path}{os.pathsep}/usr/bin:/bin", **settings}
    return subprocess.run(["sh", str(ENTRYPOINT), "api"], env=env, capture_output=True, text=True, timeout=60)


def test_the_api_runs_the_computed_number_of_processes(tmp_path):
    before = int(time.time())
    result = _run(tmp_path, workers='[ "$1 $2" = "-m eap_api.server_workers" ] && echo 3')
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[lines.index("--workers") + 1] == "3"
    assert "eap_api.app:create_app" in lines and "--no-proxy-headers" in lines
    started = int(next(line for line in lines if line.startswith("started=")).removeprefix("started="))
    assert before <= started <= int(time.time())


def test_a_refused_setting_stops_the_start(tmp_path):
    result = _run(tmp_path, workers="echo 'EAP_API_WORKERS must be a number' >&2; exit 78")
    assert result.returncode == 78
    assert "EAP_API_WORKERS" in result.stderr and "--workers" not in result.stdout


@pytest.mark.parametrize(
    ("workers", "chosen", "expected"),
    [("2", None, "shared"), ("1", None, "unset"), ("4", "memory", "memory"), ("1", "shared", "shared")],
)
def test_several_processes_share_their_limits_unless_told_otherwise(tmp_path, workers, chosen, expected):
    settings = {} if chosen is None else {"EAP_RATE_LIMIT_BACKEND": chosen}
    result = _run(tmp_path, workers=f"echo {workers}", **settings)
    assert result.returncode == 0, result.stderr
    assert f"limits={expected}" in result.stdout.splitlines()
