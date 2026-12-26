"""Target files and process control, with small `python -c` scripts standing in for the build."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from conformance_runner.processes import Proc, ProcessOwner, ProcessStartError
from conformance_runner.target import ProcessSpec, Target, TargetError, load_target

TARGETS = Path(__file__).resolve().parents[1] / "targets"
PY = sys.executable


def spec(script: str, **kw) -> ProcessSpec:
    return ProcessSpec(command=[PY, "-u", "-c", textwrap.dedent(script)], **kw)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie still answers signal 0; ps tells
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def gone(pid: int, timeout: float = 15) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.1)
    return False


def target_with(worker: ProcessSpec, api: ProcessSpec | None = None, restartable: str = "worker") -> Target:
    return Target(name="stub", base_url="http://127.0.0.1:1", auth_header="Authorization", auth_value="x",
                  worker=worker, api=api, restartable=restartable)


# A stand-in worker: ready at once; with EAP_CRASH_AT it exits (137, or 0 with STUB_EXIT_ZERO) after a moment.
WORKER = """
    import os, sys, time
    print("EAP_WORKER_READY", flush=True)
    if os.environ.get("EAP_CRASH_AT"):
        time.sleep(0.5)
        os._exit(0 if os.environ.get("STUB_EXIT_ZERO") else 137)
    time.sleep(600)
"""


def test_target_env_interpolation_and_missing_var(tmp_path):
    env = {"CONF_API_PORT": "8123", "CONF_DATABASE_URL": "postgresql://x", "CONF_DBOS_URL": "postgresql://y",
           "CONF_REPO": "/repo", "CONF_SECRETS_KEY": "not-a-real-key"}
    target = load_target(TARGETS / "python-dev.yaml", env)
    assert target.base_url == "http://127.0.0.1:8123/api/v1"
    assert target.auth_for("conf1") == "Bearer dev:conf1:alice"
    assert target.worker.ready_line == "EAP_WORKER_READY"
    assert target.worker.env["EAP_DATABASE_URL"] == "postgresql://x"
    assert "8123" in " ".join(target.api.command) and target.api.ready_http.endswith("/healthz")
    assert target.restartable == "worker"
    assert load_target(TARGETS / "python-dev-all.yaml", env).restartable == "all"

    del env["CONF_DBOS_URL"]
    with pytest.raises(TargetError) as err:
        load_target(TARGETS / "python-dev.yaml", env)
    assert "CONF_DBOS_URL" in str(err.value)


def test_ready_line_waits(tmp_path):
    started = time.monotonic()
    proc = Proc.start(spec("import time; time.sleep(1); print('EAP_WORKER_READY', flush=True); time.sleep(60)",
                           ready_line="EAP_WORKER_READY"), {}, tmp_path / "w.log", ready_timeout=20)
    try:
        assert time.monotonic() - started >= 0.9
        assert proc.running()
    finally:
        proc.stop()


def test_never_ready_fails_with_log_tail(tmp_path):
    script = "import time\nfor n in range(1, 51): print(f'L{n:02d}', flush=True)\ntime.sleep(60)"
    started = time.monotonic()
    with pytest.raises(ProcessStartError) as err:
        Proc.start(spec(script, ready_line="EAP_WORKER_READY"), {}, tmp_path / "w.log", ready_timeout=3)
    assert time.monotonic() - started < 15
    message = str(err.value)
    assert "L50" in message and "L11" in message and "L10" not in message


def test_exit_before_ready_fails_with_log(tmp_path):
    with pytest.raises(ProcessStartError) as err:
        Proc.start(spec("print('boom'); raise SystemExit(3)", ready_line="EAP_WORKER_READY"), {}, tmp_path / "w.log",
                   ready_timeout=20)
    assert "exited with 3" in str(err.value) and "boom" in str(err.value)


def test_stale_ready_line_in_log_does_not_count(tmp_path):
    log = tmp_path / "w.log"
    log.write_text("EAP_WORKER_READY\n")  # left by an earlier worker
    with pytest.raises(ProcessStartError):
        Proc.start(spec("import time; time.sleep(60)", ready_line="EAP_WORKER_READY"), {}, log, ready_timeout=1)


def test_await_crash_requires_137(tmp_path):
    owner = ProcessOwner(target_with(spec(WORKER, ready_line="EAP_WORKER_READY")), tmp_path)
    try:
        owner.ensure_started()
        owner.arm_crash("after_mcp_tool_call", "step:act:call")
        crashed = owner.worker.pid
        owner.await_crash(timeout=20)
        assert owner.worker.pid != crashed and owner.worker.running()  # a clean worker took over
        with pytest.raises(AssertionError):
            owner.await_crash(timeout=1)  # nothing is armed any more
    finally:
        owner.close()


def test_await_crash_rejects_other_exit_codes(tmp_path):
    worker = spec(WORKER, ready_line="EAP_WORKER_READY", env={"STUB_EXIT_ZERO": "1"})
    owner = ProcessOwner(target_with(worker), tmp_path)
    try:
        owner.arm_crash("model_request")
        with pytest.raises(AssertionError) as err:
            owner.await_crash(timeout=20)
        assert "exited with 0" in str(err.value)
    finally:
        owner.close()


def test_await_crash_fails_when_worker_never_crashes(tmp_path):
    never = spec("print('EAP_WORKER_READY', flush=True); import time; time.sleep(60)", ready_line="EAP_WORKER_READY")
    owner = ProcessOwner(target_with(never), tmp_path)
    try:
        owner.arm_crash("model_request")
        with pytest.raises(AssertionError) as err:
            owner.await_crash(timeout=1)
        assert "did not crash" in str(err.value)
    finally:
        owner.close()


def test_stop_kills_process_group(tmp_path):
    script = """
        import subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        print("CHILD", child.pid, flush=True)
        print("EAP_WORKER_READY", flush=True)
        time.sleep(600)
    """
    proc = Proc.start(spec(script, ready_line="EAP_WORKER_READY"), {}, tmp_path / "w.log", ready_timeout=20)
    grandchild = int(next(line for line in proc.log_path.read_text().splitlines() if line.startswith("CHILD")).split()[1])
    assert alive(proc.pid) and alive(grandchild)
    proc.stop()
    assert gone(proc.pid, 5) and gone(grandchild, 5)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=["sigterm", "ctrl-c"])
def test_signal_to_runner_leaves_no_children(tmp_path, sig):
    runner = tmp_path / "runner.py"
    runner.write_text(textwrap.dedent(f"""
        import sys, time
        from pathlib import Path
        from conformance_runner.processes import ProcessOwner
        from conformance_runner.target import ProcessSpec, Target
        worker = ProcessSpec(command=[{PY!r}, "-u", "-c", {textwrap.dedent(WORKER)!r}], ready_line="EAP_WORKER_READY")
        target = Target(name="s", base_url="x", auth_header="A", auth_value="v", worker=worker)
        owner = ProcessOwner(target, Path({str(tmp_path)!r}))
        owner.ensure_started()
        print("PID", owner.worker.pid, flush=True)
        time.sleep(600)
    """))
    runner_proc = subprocess.Popen([PY, str(runner)], stdout=subprocess.PIPE, text=True)
    try:
        line = runner_proc.stdout.readline()
        assert line.startswith("PID"), line
        worker_pid = int(line.split()[1])
        assert alive(worker_pid)
        runner_proc.send_signal(sig)
        runner_proc.wait(timeout=20)
        assert gone(worker_pid, 15), "the worker outlived the runner"
    finally:
        if runner_proc.poll() is None:
            runner_proc.kill()


def test_restartable_all_restarts_api(tmp_path):
    api = spec("print('API_UP', flush=True); import time; time.sleep(600)", ready_line="API_UP")
    owner = ProcessOwner(target_with(spec(WORKER, ready_line="EAP_WORKER_READY"), api=api, restartable="all"), tmp_path)
    try:
        owner.ensure_started()
        worker_before, api_before = owner.worker.pid, owner.api.pid
        owner.restart_worker()
        assert owner.worker.pid != worker_before and owner.api.pid != api_before
        assert gone(worker_before, 5) and gone(api_before, 5)
    finally:
        owner.close()


def test_restartable_worker_keeps_api_untouched(tmp_path):
    owner = ProcessOwner(target_with(spec(WORKER, ready_line="EAP_WORKER_READY")), tmp_path)
    try:
        owner.ensure_started()
        assert owner.api is None
        before = owner.worker.pid
        owner.restart_worker()
        assert owner.worker.pid != before
    finally:
        owner.close()


def test_restartable_none_skips(tmp_path):
    owner = ProcessOwner(target_with(spec(WORKER, ready_line="EAP_WORKER_READY"), restartable="none"), tmp_path)
    try:
        with pytest.raises(pytest.skip.Exception) as err:
            owner.restart_worker()
        assert "cannot restart processes" in str(err.value)
    finally:
        owner.close()
