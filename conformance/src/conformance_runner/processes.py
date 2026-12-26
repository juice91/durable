"""Starting, stopping and crashing the processes of the build under test.

Every process runs in its own process group (`start_new_session`), so one signal reaches `uv run`'s child as well.
`ProcessOwner` stops everything it started on exit and on SIGINT/SIGTERM: a runner that dies must not leave a
worker behind that serves the next run's queue (with crash variables still set).
"""

from __future__ import annotations

import atexit
import os
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path

import pytest

from conformance_runner.target import ProcessSpec, Target

CRASH_ENV = ("EAP_CRASH_AT", "EAP_CRASH_EVENT_KEY", "EAP_CRASH_MARKER", "EAP_CRASH_GATE_FILE")
CRASH_EXIT_CODE = 137


class ProcessStartError(Exception):
    pass


def log_tail(path: Path, lines: int = 40) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return "<no log>"


def build_env(spec: ProcessSpec, extra_env: Mapping[str, str] | None = None,
              base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of a process: the caller's, minus crash variables and the spec's `env_unset`, plus the
    spec's `env` and `extra_env`."""
    env = dict(os.environ if base_env is None else base_env)
    for name in (*CRASH_ENV, *spec.env_unset):
        env.pop(name, None)
    env.update(spec.env)
    env.update(extra_env or {})
    return env


class Proc:
    def __init__(self, spec: ProcessSpec, popen: subprocess.Popen, log_path: Path, log_offset: int = 0) -> None:
        self.spec = spec
        self.log_offset = log_offset  # the log file is appended to: only what this process wrote counts
        self.popen = popen
        self.log_path = log_path
        self.pid = popen.pid

    @classmethod
    def start(
        cls,
        spec: ProcessSpec,
        extra_env: Mapping[str, str] | None,
        log_path: Path,
        ready_timeout: float = 120,
        base_env: Mapping[str, str] | None = None,
    ) -> Proc:
        env = build_env(spec, extra_env, base_env)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        offset = log_path.stat().st_size if log_path.exists() else 0
        log = open(log_path, "ab")  # noqa: SIM115 - the child keeps writing after this function returns
        try:
            popen = subprocess.Popen(
                spec.command, env=env, cwd=spec.cwd, stdout=log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True,
            )
        finally:
            log.close()
        proc = cls(spec, popen, log_path, offset)
        try:
            proc._wait_ready(ready_timeout)
        except BaseException:
            proc.stop()
            raise
        return proc

    def _wait_ready(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            if self.spec.ready_line and self.spec.ready_line in self._own_log():
                return
            if self.spec.ready_http and _http_ok(self.spec.ready_http):
                return
            code = self.popen.poll()
            if code is not None:
                raise ProcessStartError(
                    f"{' '.join(self.spec.command)} exited with {code} before it was ready\n"
                    f"--- last 40 log lines ({self.log_path})\n{self._own_tail()}"
                )
            if time.monotonic() > deadline:
                waiting = self.spec.ready_line or self.spec.ready_http
                raise ProcessStartError(
                    f"{' '.join(self.spec.command)} was not ready within {timeout:g} s (waiting for {waiting!r})\n"
                    f"--- last 40 log lines ({self.log_path})\n{self._own_tail()}"
                )
            time.sleep(0.1)

    def _own_log(self) -> str:
        try:
            with open(self.log_path, "rb") as handle:
                handle.seek(self.log_offset)
                return handle.read().decode(errors="replace")
        except OSError:
            return ""

    def _own_tail(self, lines: int = 40) -> str:
        return "\n".join(self._own_log().splitlines()[-lines:])

    def running(self) -> bool:
        return self.popen.poll() is None

    def wait_exit(self, timeout: float) -> int | None:
        """The exit code, or None when the process is still running after `timeout` seconds."""
        try:
            return self.popen.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def stop(self, grace: float = 10) -> None:
        """SIGTERM to the whole process group, SIGKILL after `grace` seconds."""
        try:
            pgid = os.getpgid(self.pid)
        except ProcessLookupError:
            pgid = self.pid
        _signal_group(pgid, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            self.popen.poll()
            if not _group_alive(pgid):
                break
            time.sleep(0.05)
        _signal_group(pgid, signal.SIGKILL)
        try:
            self.popen.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL cannot be ignored
            pass


def _signal_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as response:  # noqa: S310 - a URL from the target file, 127.0.0.1
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


class ProcessOwner:
    """Owns the worker (and, with `restartable: all`, the API) the plugin starts."""

    def __init__(self, target: Target, log_dir: Path, base_env: Mapping[str, str] | None = None) -> None:
        self.target = target
        self.log_dir = Path(log_dir)
        self.base_env = None if base_env is None else dict(base_env)
        self.worker: Proc | None = None
        self.api: Proc | None = None
        self._armed = False
        self._lock = threading.Lock()
        self._previous: dict[int, object] = {}
        atexit.register(self.stop_all)
        self._install_signal_handlers()

    @property
    def armed(self) -> bool:
        """A crash was armed and has not been awaited."""
        return self._armed

    # ---- lifecycle

    def _env(self) -> dict[str, str]:
        extra = {}
        if self.target.fake_server_allow_env:
            extra[self.target.fake_server_allow_env] = "127.0.0.1"
        return extra

    def _start_worker(self, extra_env: Mapping[str, str] | None = None) -> None:
        assert self.target.worker is not None
        self.worker = Proc.start(
            self.target.worker, {**self._env(), **(extra_env or {})}, self.log_dir / "worker.log", base_env=self.base_env
        )

    def _start_api(self) -> None:
        if self.target.api is None:
            raise ProcessStartError("the target has restartable: all but no `api` process")
        self.api = Proc.start(self.target.api, self._env(), self.log_dir / "api.log", base_env=self.base_env)

    def _require_restartable(self) -> None:
        if self.target.restartable == "none":
            pytest.skip("target cannot restart processes")

    def ensure_started(self) -> None:
        """A clean worker (and API under `all`) is running."""
        self._require_restartable()
        with self._lock:
            if self.target.restartable == "all" and (self.api is None or not self.api.running()):
                self._start_api()
            if self.worker is None or not self.worker.running():
                self._start_worker()

    def restart_worker(self, extra_env: Mapping[str, str] | None = None) -> None:
        self._require_restartable()
        with self._lock:
            if self.worker is not None:
                self.worker.stop()
                self.worker = None
            if self.target.restartable == "all":
                if self.api is not None:
                    self.api.stop()
                    self.api = None
                self._start_api()
            self._start_worker(extra_env)

    def arm_crash(self, point: str, event_key: str | None = None) -> None:
        """Restart the worker so that it exits 137 at `point` (once: the marker file is fresh)."""
        fd, marker = tempfile.mkstemp(prefix="conformance-crash-")
        os.close(fd)
        os.unlink(marker)  # the hook fires only while the marker does not exist
        extra = {"EAP_CRASH_AT": point, "EAP_CRASH_MARKER": marker}
        if event_key:
            extra["EAP_CRASH_EVENT_KEY"] = event_key
        self.restart_worker(extra)
        self._armed = True

    def await_crash(self, timeout: float = 120) -> None:
        """The armed worker must exit 137 within `timeout`; then a clean worker is started."""
        if not self._armed or self.worker is None:
            raise AssertionError("await_crash: no crash was armed (use arm_crash first)")
        code = self.worker.wait_exit(timeout)
        self._armed = False
        if code is None:
            raise AssertionError(
                f"await_crash: the worker did not crash within {timeout:g} s (the crash point was never reached)\n"
                f"--- worker log\n{log_tail(self.worker.log_path)}"
            )
        if code != CRASH_EXIT_CODE:
            raise AssertionError(
                f"await_crash: the worker exited with {code}, expected {CRASH_EXIT_CODE}\n"
                f"--- worker log\n{log_tail(self.worker.log_path)}"
            )
        with self._lock:
            self.worker = None
            self._start_worker()

    def stop_worker(self) -> None:
        with self._lock:
            if self.worker is not None:
                self.worker.stop()
                self.worker = None

    def stop_all(self) -> None:
        for proc_name in ("worker", "api"):
            proc = getattr(self, proc_name)
            if proc is not None:
                proc.stop()
                setattr(self, proc_name, None)

    # ---- signals

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        for sig in (signal.SIGINT, signal.SIGTERM):
            self._previous[sig] = signal.signal(sig, self._on_signal)

    def _on_signal(self, signum: int, frame: object) -> None:
        self.stop_all()
        previous = self._previous.get(signum)
        if callable(previous):
            previous(signum, frame)  # KeyboardInterrupt for SIGINT
            return
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    def close(self) -> None:
        self.stop_all()
        if threading.current_thread() is threading.main_thread():
            for sig, previous in self._previous.items():
                signal.signal(sig, previous if previous is not None else signal.SIG_DFL)
        self._previous.clear()
        atexit.unregister(self.stop_all)
