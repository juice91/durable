"""Harness for the task-9 crash-injection matrix (see README.md in this directory).

Everything here is real: the dev Postgres (eap_app + eap_dbos), `python -m eap_worker` subprocesses
killed by the worker's own crash hook (`os._exit(137)`, no cleanup, like `kill -9`), the FastAPI app
(in-process, through TestClient) for POST/SSE, and a LISTEN connection for the transient deltas.

Isolation: every test gets a private DBOS system schema, application version and executor id, so
its workers never recover or dequeue anything but its own run; the schema is dropped afterwards and
the test's tenant rows, events, side effects and fake tickets are deleted.
"""

from __future__ import annotations

import contextlib
import faulthandler
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_DB_URL = os.environ.get(
    "EAP_TEST_DATABASE_URL", "postgresql+psycopg://eap_app:eap_app_password@localhost:54329/eap_app"
)
DBOS_DB_URL = os.environ.get("EAP_TEST_DBOS_URL", "postgresql://eap_dbos:eap_dbos_password@localhost:54329/eap_dbos")
TEST_HARD_TIMEOUT_S = 240
TICKET_SPEC = {
    "name": "Support triage",
    "instructions": "Open a ticket for the user's problem, then confirm it.",
    "model": {"provider": "test", "name": "ticket"},
    "tools": ["tickets.create"],
}


def _libpq(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def _postgres_unavailable() -> str | None:
    import psycopg

    for name, url in (("eap_app", APP_DB_URL), ("eap_dbos", DBOS_DB_URL)):
        if not url.startswith("postgresql"):
            return f"{name} URL is not Postgres ({url.split(':', 1)[0]})"
        try:
            psycopg.connect(_libpq(url), connect_timeout=3).close()
        except Exception as exc:  # noqa: BLE001
            return f"Postgres {name} unreachable ({type(exc).__name__}); start it with: bash scripts/dev-db.sh up"
    return None


_PG_SKIP_REASON = _postgres_unavailable()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if _PG_SKIP_REASON is None:
        return
    marker = pytest.mark.skip(reason=f"crash-injection matrix needs the dev Postgres: {_PG_SKIP_REASON}")
    for item in items:
        if Path(str(item.fspath)).resolve().is_relative_to(Path(__file__).parent):
            item.add_marker(marker)


# --------------------------------------------------------------------------- timeouts


@pytest.fixture(autouse=True)
def hard_timeout() -> Iterator[None]:
    """Fail a test (SIGALRM) after TEST_HARD_TIMEOUT_S; dump tracebacks and exit if even that hangs."""

    def _alarm(signum: int, frame: Any) -> None:
        raise TimeoutError(f"test exceeded its {TEST_HARD_TIMEOUT_S}s hard timeout")

    previous = signal.signal(signal.SIGALRM, _alarm)
    signal.setitimer(signal.ITIMER_REAL, TEST_HARD_TIMEOUT_S)
    faulthandler.dump_traceback_later(TEST_HARD_TIMEOUT_S + 30, exit=True)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        faulthandler.cancel_dump_traceback_later()


def wait_for(predicate: Callable[[], Any], *, timeout: float, what: str, interval: float = 0.2) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


# --------------------------------------------------------------------------- worker subprocess


class WorkerProcess:
    """`python -m eap_worker` with stdout+stderr in a log file."""

    READY = "EAP_WORKER_READY"

    def __init__(self, env: dict[str, str], log_path: Path, argv: list[str] | None = None) -> None:
        self.log_path = log_path
        self._log = log_path.open("w")
        self.proc = subprocess.Popen(
            argv or [sys.executable, "-m", "eap_worker"],
            cwd=REPO_ROOT, env=env, stdout=self._log, stderr=subprocess.STDOUT,
        )

    def log(self) -> str:
        return self.log_path.read_text() if self.log_path.exists() else ""

    def wait_ready(self, timeout: float = 60) -> None:
        def ready() -> bool:
            if self.proc.poll() is not None:
                raise AssertionError(f"process exited early ({self.proc.returncode}):\n{self.log()[-4000:]}")
            return self.READY in self.log()

        wait_for(ready, timeout=timeout, what=f"process ready ({self.log_path.name})")

    def wait_exit(self, timeout: float = 90) -> int:
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill()
            raise AssertionError(f"worker did not hit its crash point in {timeout}s:\n{self.log()[-4000:]}")

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=10)
        if not self._log.closed:
            self._log.close()

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                pass
        self.kill()


class ApiProcess(WorkerProcess):
    """The real API (`eap_api.app:create_app` under uvicorn) in its own process: `api_server.py`
    binds 127.0.0.1 on a free port, logs at INFO to stdout (captured in a log file) and prints
    `EAP_API_READY port=<n>` once /healthz answers."""

    READY = "EAP_API_READY"

    def __init__(self, env: dict[str, str], log_path: Path) -> None:
        super().__init__(env, log_path, [sys.executable, str(Path(__file__).with_name("api_server.py"))])

    @property
    def base_url(self) -> str:
        import re

        match = re.search(r"EAP_API_READY port=(\d+)", self.log())
        assert match, self.log()[-4000:]
        return f"http://127.0.0.1:{match.group(1)}"


# --------------------------------------------------------------------------- deltas (LISTEN)


class DeltaListener:
    """LISTEN eap_run_deltas on eap_app (where the worker NOTIFYs); keeps payloads for one run."""

    def __init__(self, conninfo: str, run_id: str) -> None:
        self.conninfo = conninfo
        self.run_id = run_id
        self.payloads: list[dict[str, Any]] = []
        self.error: BaseException | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="delta-listener", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=15):
            raise AssertionError(f"LISTEN did not start: {self.error!r}")

    def _run(self) -> None:
        import psycopg

        try:
            with psycopg.connect(self.conninfo, autocommit=True, connect_timeout=5) as conn:
                conn.execute("LISTEN eap_run_deltas")
                self._ready.set()
                while not self._stop.is_set():
                    for notify in conn.notifies(timeout=0.3):
                        payload = json.loads(notify.payload)
                        if payload.get("run_id") == self.run_id:
                            self.payloads.append(payload)
        except BaseException as exc:  # noqa: BLE001 - surfaced through .error / close()
            self.error = exc
            self._ready.set()

    def close(self) -> list[dict[str, Any]]:
        self._stop.set()
        self._thread.join(timeout=10)
        if self.error is not None:
            raise AssertionError(f"delta listener failed: {self.error!r}")
        return list(self.payloads)


# --------------------------------------------------------------------------- SSE


@dataclass
class Frame:
    event: str | None = None
    id: str | None = None
    data: Any = None
    comments: list[str] = field(default_factory=list)


def read_sse(client: Any, url: str, headers: dict[str, str], *, deadline_s: float = 30.0) -> list[Frame]:
    """Read one SSE response to its end (the server closes it after the terminal event)."""
    frames: list[Frame] = []
    deadline = time.monotonic() + deadline_s
    with client.stream("GET", url, headers=headers) as response:
        assert response.status_code == 200, response.read()
        assert response.headers["content-type"].startswith("text/event-stream")
        frame = Frame()
        for line in response.iter_lines():
            if time.monotonic() > deadline:
                raise AssertionError(f"SSE read of {url} exceeded {deadline_s}s")
            if line == "":
                if frame.event or frame.comments or frame.data is not None:
                    frames.append(frame)
                    if len(frames) > 1000:
                        raise AssertionError("more than 1000 SSE frames")
                frame = Frame()
            elif line.startswith(":"):
                frame.comments.append(line[1:].strip())
            else:
                name, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                if name == "event":
                    frame.event = value
                elif name == "id":
                    frame.id = value
                elif name == "data":
                    frame.data = json.loads(value)
    return frames


# --------------------------------------------------------------------------- the harness


@dataclass
class EventRow:
    seq: int
    event_key: str
    type: str
    data: dict[str, Any]
    ts: Any = None


class Harness:
    """One test's world: private DBOS schema/version/executor, a tenant, the API, worker processes."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from fastapi.testclient import TestClient
        from sqlalchemy import create_engine

        from eap_api.app import create_app
        from eap_api.sse import StreamSettings, get_stream_settings

        suffix = uuid.uuid4().hex[:10]
        self.tmp_path = tmp_path
        self.schema = f"eap_recovery_{suffix}"
        from eap_db.testing import create_commented_schema

        create_commented_schema(DBOS_DB_URL.replace("postgresql://", "postgresql+psycopg://", 1), self.schema)
        self.app_version = f"m1-recovery-{suffix}"
        self.executor_id = f"recovery-{suffix}"
        self.tenant = f"trec{suffix}"
        self.headers = {"Authorization": f"Bearer dev:{self.tenant}:alice"}
        self.run_ids: list[str] = []
        self.workers: list[WorkerProcess] = []
        self.apis: list[ApiProcess] = []
        self._http_clients: list[Any] = []
        self.listeners: list[DeltaListener] = []
        self.env = {
            "EAP_AUTH_MODE": "dev",
            "EAP_DATABASE_URL": APP_DB_URL,
            "EAP_DBOS_URL": DBOS_DB_URL,
            "EAP_DBOS_SYSTEM_SCHEMA": self.schema,
            "EAP_APP_VERSION": self.app_version,
            "EAP_EXECUTOR_ID": self.executor_id,
            "EAP_QUEUE_POLL_SECONDS": "0.2",
            "PYTHONUNBUFFERED": "1",
        }
        # The in-process API reads these at create_app (LauncherSettings.from_env).
        for key, value in self.env.items():
            monkeypatch.setenv(key, value)
        for key in [k for k in os.environ if k.startswith("EAP_CRASH")]:
            monkeypatch.delenv(key)

        self.engine = create_engine(APP_DB_URL, pool_pre_ping=True)
        self.app = create_app(database_url=APP_DB_URL)
        self.app.dependency_overrides[get_stream_settings] = lambda: StreamSettings(
            poll_interval=0.1, heartbeat_interval=10.0
        )
        self._client_cm = TestClient(self.app)
        self.client = self._client_cm.__enter__()

    # ---- processes

    def process_env(self, extra_env: dict[str, str | None] | None = None) -> dict[str, str]:
        """The environment of a worker or API process: ours, the test's EAP_* settings, then
        `extra_env` (a None value removes that variable). Never any EAP_CRASH* setting."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("EAP_CRASH")}
        env.update(self.env)
        for key, value in (extra_env or {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return env

    def start_worker(
        self,
        name: str,
        *,
        crash_at: str | None = None,
        event_key: str | None = None,
        extra_env: dict[str, str | None] | None = None,
    ) -> WorkerProcess:
        env = self.process_env(extra_env)
        if crash_at:
            env["EAP_CRASH_AT"] = crash_at
            # Belt and braces: even an inherited env cannot crash twice.
            env["EAP_CRASH_MARKER"] = str(self.crash_marker)
            if event_key:
                env["EAP_CRASH_EVENT_KEY"] = event_key
        worker = WorkerProcess(env, self.tmp_path / f"{name}.log")
        self.workers.append(worker)
        worker.wait_ready()
        return worker

    def start_api(self, name: str = "api", *, extra_env: dict[str, str | None] | None = None) -> ApiProcess:
        """Start the real API in its own process and point `self.client` (POST, GET, SSE) at it over
        real HTTP. The in-process app built in __init__ stays unused from then on."""
        import httpx2

        api = ApiProcess(self.process_env(extra_env), self.tmp_path / f"{name}.log")
        self.apis.append(api)
        api.wait_ready()
        self.client = httpx2.Client(base_url=api.base_url, timeout=60.0)
        self._http_clients.append(self.client)
        return api

    @property
    def crash_marker(self) -> Path:
        return self.tmp_path / "crash.marker"

    def listen_deltas(self, run_id: str) -> DeltaListener:
        listener = DeltaListener(_libpq(APP_DB_URL), run_id)
        self.listeners.append(listener)
        return listener

    # ---- API

    def create_published_agent(self, spec: dict[str, Any] | None = None) -> str:
        r = self.client.post("/api/v1/agents", json={"spec": spec or TICKET_SPEC}, headers=self.headers)
        assert r.status_code == 201, r.text
        agent_id = r.json()["id"]
        r = self.client.post(f"/api/v1/agents/{agent_id}/versions", headers=self.headers)
        assert r.status_code == 201, r.text
        return agent_id

    def post_run(self, agent_id: str, run_id: str, input_text: str) -> Any:
        if run_id not in self.run_ids:
            self.run_ids.append(run_id)
        return self.client.post(
            f"/api/v1/agents/{agent_id}/runs",
            json={"run_id": run_id, "input": input_text, "version": None},
            headers=self.headers,
        )

    def create_conversation(self, agent_id: str) -> str:
        r = self.client.post(f"/api/v1/agents/{agent_id}/conversations", json={}, headers=self.headers)
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def post_turn(self, conversation_id: str, run_id: str, input_text: str, headers: dict[str, str] | None = None) -> Any:
        if run_id not in self.run_ids:
            self.run_ids.append(run_id)
        return self.client.post(
            f"/api/v1/conversations/{conversation_id}/runs",
            json={"run_id": run_id, "input": input_text},
            headers=headers or self.headers,
        )

    def publish_agent_version(self, agent_id: str, spec: dict[str, Any]) -> int:
        """Replace an agent's draft and publish it; returns the new version number."""
        r = self.client.patch(f"/api/v1/agents/{agent_id}", json={"spec": spec}, headers=self.headers)
        assert r.status_code == 200, r.text
        r = self.client.post(f"/api/v1/agents/{agent_id}/versions", headers=self.headers)
        assert r.status_code == 201, r.text
        return r.json()["version"]

    def create_published_workflow(self, spec: dict[str, Any]) -> str:
        r = self.client.post("/api/v1/workflows", json={"spec": spec}, headers=self.headers)
        assert r.status_code == 201, r.text
        workflow_id = r.json()["id"]
        r = self.client.post(f"/api/v1/workflows/{workflow_id}/versions", headers=self.headers)
        assert r.status_code == 201, r.text
        return workflow_id

    def post_workflow_run(self, workflow_id: str, run_id: str, input_value: dict[str, Any]) -> Any:
        if run_id not in self.run_ids:
            self.run_ids.append(run_id)
        return self.client.post(
            f"/api/v1/workflows/{workflow_id}/runs",
            json={"run_id": run_id, "input": input_value},
            headers=self.headers,
        )

    def decide(self, run_id: str, step_id: str, decision: str = "approve", comment: str | None = None) -> Any:
        return self.client.post(
            f"/api/v1/workflows/runs/{run_id}/steps/{step_id}/{decision}",
            json={"comment": comment} if comment is not None else {},
            headers=self.headers,
        )

    def sse(self, run_id: str, *, after_seq: int | None = None, last_event_id: int | None = None) -> list[Frame]:
        url = f"/api/v1/runs/{run_id}/stream"
        if after_seq is not None:
            url += f"?after_seq={after_seq}"
        headers = dict(self.headers)
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        return read_sse(self.client, url, headers)

    # ---- database inspection

    def sql(self, query: str, **params: Any) -> list[Any]:
        from sqlalchemy import text

        with self.engine.connect() as conn:
            return list(conn.execute(text(query), params))

    def events(self, run_id: str) -> list[EventRow]:
        return [
            EventRow(r.seq, r.event_key, r.type, r.data, r.ts)
            for r in self.sql(
                "SELECT seq, event_key, type, data, ts FROM execution_events WHERE run_id = :r ORDER BY seq", r=run_id
            )
        ]

    def run_row(self, run_id: str) -> dict[str, Any]:
        rows = self.sql("SELECT status, output, error FROM runs WHERE id = :r AND tenant_id = :t", r=run_id, t=self.tenant)
        assert len(rows) == 1, f"expected one runs row for {run_id}, got {len(rows)}"
        return dict(rows[0]._mapping)

    def tickets(self, run_id: str) -> list[Any]:
        return self.sql("SELECT * FROM fake_external_tickets WHERE idempotency_key LIKE :p", p=f"{run_id}:%")

    def ticket_calls(self, run_id: str) -> int:
        return self.sql(
            "SELECT count(*) FROM fake_external_ticket_calls WHERE idempotency_key LIKE :p", p=f"{run_id}:%"
        )[0][0]

    def side_effect_states(self) -> list[str]:
        return [r[0] for r in self.sql("SELECT state FROM side_effects WHERE tenant_id = :t", t=self.tenant)]

    def workflows(self, run_id: str) -> list[tuple[str, str, int]]:
        """(status, executor_id, recovery_attempts) of every DBOS workflow with this id."""
        import psycopg

        with psycopg.connect(_libpq(DBOS_DB_URL), connect_timeout=5) as conn:
            exists = conn.execute("SELECT to_regclass(%s)", (f'"{self.schema}".workflow_status',)).fetchone()[0]
            if exists is None:
                return []
            return [
                tuple(r)
                for r in conn.execute(
                    f'SELECT status, executor_id, recovery_attempts FROM "{self.schema}".workflow_status '
                    "WHERE workflow_uuid = %s",
                    (run_id,),
                )
            ]

    def child_runs(self, run_id: str) -> list[tuple[str, str, str, int]]:
        """(id, parent_step_id, status, agent_version) of the agent runs a workflow run spawned."""
        return [
            (str(r.id), r.parent_step_id, r.status, r.agent_version)
            for r in self.sql(
                "SELECT id, parent_step_id, status, agent_version FROM runs WHERE parent_run_id = :r "
                "ORDER BY parent_step_id, id",
                r=run_id,
            )
        ]

    def workflows_with_prefix(self, prefix: str) -> list[tuple[str, str, str]]:
        """(workflow_uuid, name, status) of every DBOS workflow whose id starts with `prefix`
        (a workflow run and its parallel branches `{run_id}:{parallel}:{branch}`)."""
        import psycopg

        with psycopg.connect(_libpq(DBOS_DB_URL), connect_timeout=5) as conn:
            exists = conn.execute("SELECT to_regclass(%s)", (f'"{self.schema}".workflow_status',)).fetchone()[0]
            if exists is None:
                return []
            return [
                tuple(r)
                for r in conn.execute(
                    f'SELECT workflow_uuid, name, status FROM "{self.schema}".workflow_status '
                    "WHERE workflow_uuid LIKE %s ORDER BY workflow_uuid",
                    (prefix + "%",),
                )
            ]

    def dbos_steps(self, workflow_id: str) -> list[tuple[int, str]]:
        """(function_id, function_name) of every step DBOS has checkpointed for one workflow."""
        import psycopg

        with psycopg.connect(_libpq(DBOS_DB_URL), connect_timeout=5) as conn:
            exists = conn.execute("SELECT to_regclass(%s)", (f'"{self.schema}".operation_outputs',)).fetchone()[0]
            if exists is None:
                return []
            return [
                tuple(r)
                for r in conn.execute(
                    f'SELECT function_id, function_name FROM "{self.schema}".operation_outputs '
                    "WHERE workflow_uuid = %s ORDER BY function_id",
                    (workflow_id,),
                )
            ]

    def wait_terminal(self, run_id: str, timeout: float = 90) -> dict[str, Any]:
        """The runs row once it is completed, skipped, failed or needs_attention and the run's DBOS
        workflow has ended too.

        The row turns terminal in `eap.finish_run`, a step: the workflow records the steps after it
        (spans, post-turn memory) and its own outcome later. Asserting DBOS state, or the step list,
        straight after the row is a race."""
        terminal = {"completed", "skipped", "failed", "needs_attention"}

        def done() -> dict[str, Any] | None:
            run = self.run_row(run_id)
            return run if run["status"] in terminal else None

        try:
            run = wait_for(done, timeout=timeout, what=f"run {run_id} to reach a terminal status")
            self.wait_workflow_ended(run_id, timeout=timeout)
        except AssertionError as exc:
            raise AssertionError(f"{exc}\n{self.worker_logs()}") from None
        return run

    def wait_workflow_ended(self, workflow_id: str, timeout: float = 90) -> None:
        """Until DBOS holds no unfinished workflow with this id (children it awaited ended before it)."""
        unfinished = {"PENDING", "ENQUEUED", "DELAYED"}
        wait_for(lambda: not unfinished & {w[0] for w in self.workflows(workflow_id)}, timeout=timeout,
                 what=f"the DBOS workflow of {workflow_id} to end")

    def wait_event(self, run_id: str, event_key: str, timeout: float = 60) -> EventRow:
        def found() -> EventRow | None:
            return next((e for e in self.events(run_id) if e.event_key == event_key), None)

        try:
            return wait_for(found, timeout=timeout, what=f"event {event_key} of run {run_id}")
        except AssertionError as exc:
            raise AssertionError(f"{exc}\n{self.worker_logs()}") from None

    def wait_completed(self, run_id: str, timeout: float = 90) -> dict[str, Any]:
        run = self.wait_terminal(run_id, timeout=timeout)
        assert run["status"] == "completed", (run, self.worker_logs())
        return run

    def worker_logs(self) -> str:
        return "\n".join(f"--- {w.log_path.name}\n{w.log()[-3000:]}" for w in [*self.workers, *self.apis])

    # ---- teardown

    def close(self) -> None:
        import psycopg
        from sqlalchemy import text

        for listener in self.listeners:
            with contextlib.suppress(Exception):
                listener.close()
        for worker in self.workers:
            with contextlib.suppress(Exception):
                worker.stop()
        for client in self._http_clients:
            with contextlib.suppress(Exception):
                client.close()
        for api in self.apis:
            with contextlib.suppress(Exception):
                api.stop()
        with contextlib.suppress(Exception):
            self._client_cm.__exit__(None, None, None)
        try:
            with self.engine.begin() as conn:
                run_ids = [r[0] for r in conn.execute(text("SELECT id FROM runs WHERE tenant_id = :t"), {"t": self.tenant})]
                for run_id in {*run_ids, *self.run_ids}:
                    conn.execute(text("DELETE FROM execution_events WHERE run_id = :r"), {"r": run_id})
                    for table in ("fake_external_tickets", "fake_external_ticket_calls"):
                        if conn.execute(text("SELECT to_regclass(:t)"), {"t": table}).scalar():
                            conn.execute(text(f"DELETE FROM {table} WHERE idempotency_key LIKE :p"), {"p": f"{run_id}:%"})
                conn.execute(text("DELETE FROM run_model_requests WHERE tenant_id = :t"), {"t": self.tenant})
                # RAG and memory rows (RM.20): memory rows reference runs and conversations;
                # knowledge bases cascade to their documents and chunks.
                for table in (
                    "memory_observations", "message_embeddings", "memory_forget_watermarks",
                    "working_memories", "knowledge_bases",
                    # Agent capabilities (AC.18): eval suites cascade to their cases and results;
                    # pending_approvals cascade from runs.
                    "eval_suites",
                ):
                    if conn.execute(text("SELECT to_regclass(:t)"), {"t": table}).scalar():
                        conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": self.tenant})
                conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": self.tenant})
                conn.execute(text("DELETE FROM conversations WHERE tenant_id = :t"), {"t": self.tenant})
                conn.execute(text("DELETE FROM side_effects WHERE tenant_id = :t"), {"t": self.tenant})
                conn.execute(
                    text("DELETE FROM agent_versions WHERE agent_id IN (SELECT id FROM agents WHERE tenant_id = :t)"),
                    {"t": self.tenant},
                )
                conn.execute(text("DELETE FROM agents WHERE tenant_id = :t"), {"t": self.tenant})
                conn.execute(text("DELETE FROM workflow_versions WHERE tenant_id = :t"), {"t": self.tenant})
                conn.execute(text("DELETE FROM workflows WHERE tenant_id = :t"), {"t": self.tenant})
                conn.execute(text("DELETE FROM mcp_server_secrets WHERE tenant_id = :t"), {"t": self.tenant})
                conn.execute(text("DELETE FROM mcp_servers WHERE tenant_id = :t"), {"t": self.tenant})
        finally:
            self.engine.dispose()
            with psycopg.connect(_libpq(DBOS_DB_URL), autocommit=True, connect_timeout=5) as conn:
                conn.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    h = Harness(tmp_path, monkeypatch)
    try:
        yield h
    finally:
        h.close()


# --------------------------------------------------------------------------- end-of-run summary

RECOVERY_REPORT: list[str] = []


@pytest.fixture
def report() -> Callable[[str], None]:
    return RECOVERY_REPORT.append


def pytest_terminal_summary(terminalreporter: Any) -> None:
    if RECOVERY_REPORT:
        terminalreporter.section("crash-injection matrix")
        for line in RECOVERY_REPORT:
            terminalreporter.write_line(line)
