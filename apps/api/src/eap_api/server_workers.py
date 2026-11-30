"""How many API processes this pod runs: `python -m eap_api.server_workers` prints the number the image's entrypoint
passes to `uvicorn --workers`.

`EAP_API_WORKERS` (1..32) sets it. Unset: one process per whole CPU of the container's cgroup limit, at least 1 and at
most DEFAULT_MAX; without a limit, 2 on a machine with at least two CPUs. Every process has its own database pools, so
the connection budget grows with this number (docs/configuration.md).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

WORKERS_ENV = "EAP_API_WORKERS"
MAX_WORKERS = 32
DEFAULT_MAX = 4  # the default's cap: past it, memory and database connections are an operator's decision
DEFAULT_WITHOUT_LIMIT = 2
CGROUP_ROOT = Path("/sys/fs/cgroup")
EXIT_CONFIG = 78


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def cpu_limit(root: Path = CGROUP_ROOT) -> float | None:
    """The container's CPU limit in CPUs (cgroup v2 `cpu.max`, else v1 CFS quota), None when there is none."""
    parts = _read(root / "cpu.max").split()
    if len(parts) != 2:
        parts = [_read(root / "cpu" / "cpu.cfs_quota_us"), _read(root / "cpu" / "cpu.cfs_period_us")]
    try:
        quota, period = int(parts[0]), int(parts[1])
    except ValueError:  # "max", or no such file
        return None
    return quota / period if quota > 0 and period > 0 else None


def api_workers(
    env: Mapping[str, str] | None = None, *, cgroup_root: Path = CGROUP_ROOT, cpus: int | None = None
) -> int:
    """The number of API processes (module docstring). ValueError for a malformed EAP_API_WORKERS."""
    env = os.environ if env is None else env
    raw = env.get(WORKERS_ENV, "").strip()
    if raw:
        if not raw.isdigit() or not 1 <= int(raw) <= MAX_WORKERS:
            raise ValueError(f"{WORKERS_ENV} must be a whole number from 1 to {MAX_WORKERS}")
        return int(raw)
    limit = cpu_limit(cgroup_root)
    if limit is not None:
        return max(1, min(int(limit), DEFAULT_MAX))
    return max(1, min(cpus or 1, DEFAULT_WITHOUT_LIMIT))


def main() -> int:
    try:
        workers = api_workers(cpus=os.cpu_count())
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return EXIT_CONFIG
    print(workers)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
