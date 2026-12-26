"""`python -m conformance_runner.launch <target file> api|worker`: run one process of the target with the target's
environment (what `run.sh` starts for the parallel pass, so the environment is written in one place only)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from conformance_runner.processes import build_env
from conformance_runner.target import load_target


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[2] not in ("api", "worker"):
        print("usage: python -m conformance_runner.launch <target file> api|worker", file=sys.stderr)
        return 2
    target = load_target(Path(argv[1]), os.environ)
    spec = target.api if argv[2] == "api" else target.worker
    if spec is None:
        print(f"the target has no {argv[2]} process", file=sys.stderr)
        return 2
    extra = {target.fake_server_allow_env: "127.0.0.1"} if target.fake_server_allow_env else {}
    env = build_env(spec, extra)
    if spec.cwd:
        os.chdir(spec.cwd)
    # Intended: the command comes from the operator's own target file, and running it is the launcher's purpose.
    # nosemgrep: python.lang.security.audit.dangerous-os-exec-tainted-env-args.dangerous-os-exec-tainted-env-args
    os.execvpe(spec.command[0], spec.command, env)
    return 0  # unreachable


if __name__ == "__main__":
    sys.exit(main(sys.argv))
