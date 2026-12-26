"""Case execution against a stub HTTP server that answers a fixed set of routes."""

from __future__ import annotations

import json
import re
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conformance_runner.cases import load_case, load_event_types
from conformance_runner.execute import run_case
from conformance_runner.target import Target

EVENT_TYPES = load_event_types(Path(__file__).resolve().parents[1] / "event-types.yaml")


class Stub:
    """A tiny API: agents, runs, events, cancel. `run_status` and `events` can be overridden per test."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []  # method, path, tenant
        self.run_status = "completed"
        self.events: list[dict] = [{"seq": 0, "type": "run_started", "data": {}}, {"seq": 1, "type": "run_completed", "data": {}}]
        self.response_headers: dict[str, str] = {}
        self.other_tenants_see_agents = False
        self.runs_in_progress: list[dict] = []
        self.cancel_ends_run = True
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # silence
                pass

            def _send(self, status, body=None, headers=None):
                payload = json.dumps(body if body is not None else {}).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                for k, v in {**stub.response_headers, **(headers or {})}.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(payload)

            def _handle(self, method):
                length = int(self.headers.get("content-length") or 0)
                if length:
                    self.rfile.read(length)
                path = self.path.split("?")[0]
                match = re.search(r"dev:(conf[0-9a-f]+):", self.headers.get("authorization", ""))
                tenant = match.group(1) if match else "?"
                stub.calls.append((method, self.path, tenant))
                if method == "POST" and path == "/api/v1/agents":
                    return self._send(201, {"id": "a1"})
                if method == "POST" and path.endswith("/versions"):
                    return self._send(201, {"version": 1})
                if method == "POST" and re.fullmatch(r"/api/v1/agents/[^/]+/runs", path):
                    return self._send(201, {"run_id": "r"})
                if method == "GET" and path == "/api/v1/agents":
                    return self._send(200, [])
                if method == "GET" and path == "/api/v1/agents/a1":
                    first = stub.calls[0][2]
                    return self._send(200 if (tenant == first or stub.other_tenants_see_agents) else 404, {"id": "a1"})
                if method == "GET" and re.fullmatch(r"/api/v1/runs/[^/]+", path):
                    return self._send(200, {"status": stub.run_status})
                if method == "GET" and path.endswith("/events"):
                    return self._send(200, stub.events)
                if method == "POST" and path.endswith("/cancel"):
                    if stub.cancel_ends_run:
                        stub.run_status = "cancelled"
                    return self._send(202, {})
                if method == "GET" and path == "/api/v1/runs":
                    return self._send(200, {"items": stub.runs_in_progress, "next_before": None})
                if method == "GET" and path in ("/api/v1/workflows/schedules", "/api/v1/webhook-triggers"):
                    return self._send(200, {"items": []})
                return self._send(404, {"detail": "not here"})

            do_GET = lambda self: self._handle("GET")  # noqa: E731
            do_POST = lambda self: self._handle("POST")  # noqa: E731

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def target(self) -> Target:
        return Target(name="stub", base_url=self.url, auth_header="Authorization",
                      auth_value="Bearer dev:{tenant}:alice", worker=None)


class StubOwner:
    def __init__(self) -> None:
        self.armed = False
        self.actions: list[str] = []

    def ensure_started(self):
        self.actions.append("ensure_started")

    def arm_crash(self, point, event_key=None):
        self.actions.append("arm_crash")

    def await_crash(self, timeout=120):
        self.actions.append("await_crash")

    def restart_worker(self, extra_env=None):
        self.actions.append("restart_worker")


@pytest.fixture
def stub():
    s = Stub()
    yield s
    s.close()


def case_file(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "case.yaml"
    path.write_text(textwrap.dedent(body))
    return path


HEAD = """\
id: stub-case
requirements: [NFR-3]
asserts: {NFR-3: "A sentence."}
setup:
  - agent: {name: echo, spec: {name: Echo, model: {provider: test, name: echo}}, publish: true}
"""


def run(stub: Stub, tmp_path: Path, body: str, owner=None, state_dir=None) -> None:
    case = load_case(case_file(tmp_path, body), EVENT_TYPES)
    run_case(case, stub.target(), owner, None, state_dir=state_dir)


def test_wait_timeout_reports_status_and_last_types(stub, tmp_path):
    stub.run_status = "running"
    stub.cancel_ends_run = True
    stub.events = [{"seq": i, "type": "step_started" if i % 2 else "step_completed", "data": {"step_id": f"s{i}"}}
                   for i in range(12)]
    body = HEAD + """\
steps:
  - start_run: {agent: echo, input: hi, as: run}
  - wait: {run: run, status: [completed], within: 1}
"""
    with pytest.raises(AssertionError) as err:
        run(stub, tmp_path, body)
    message = str(err.value)
    assert "running" in message
    assert "last 10 event types" in message
    assert "step_started:s11" in message and "step_completed:s2" in message
    assert "s1'" not in message  # only the last 10: s2..s11


def test_request_expect_headers_case_insensitive(stub, tmp_path):
    stub.response_headers = {"ETag": '"1"'}
    ok = """\
id: hdr
steps:
  - request: {method: GET, path: /agents, expect_status: 200, expect_headers: {etag: '"1"'}}
"""
    run(stub, tmp_path, ok)
    bad = ok.replace("'\"1\"'", "'\"2\"'")
    with pytest.raises(AssertionError) as err:
        run(stub, tmp_path, bad)
    assert "etag" in str(err.value).lower()


def test_cleanup_cancels_unfinished_runs(stub, tmp_path):
    stub.run_status = "running"
    body = HEAD + """\
steps:
  - start_run: {agent: echo, input: hi, as: run}
"""
    run(stub, tmp_path, body)  # the case itself passes; cleanup must cancel the running run
    assert any(m == "POST" and p.endswith("/cancel") for m, p, _ in stub.calls)


def test_cleanup_failure_is_reported_when_the_case_passed(stub, tmp_path):
    stub.run_status = "running"
    stub.cancel_ends_run = False
    body = HEAD + """\
steps:
  - start_run: {agent: echo, input: hi, as: run}
"""
    import conformance_runner.execute as execute

    original = execute.time.monotonic
    ticks = iter(range(10_000))
    # make the 60 s cleanup deadline pass at once instead of waiting a minute
    execute.time.monotonic = lambda: next(ticks) * 30.0
    try:
        with pytest.raises(AssertionError) as err:
            run(stub, tmp_path, body)
    finally:
        execute.time.monotonic = original
    assert "cleanup" in str(err.value) and "did not end" in str(err.value)


def test_quiet_check_blocks_crash_case(stub, tmp_path):
    (tmp_path / "tenants.txt").write_text("confaaaaaaaaaaaa\n")
    stub.runs_in_progress = [{"run_id": "run-left-over", "status": "running"}]
    owner = StubOwner()
    body = HEAD + """\
steps:
  - arm_crash: {point: after_mcp_tool_call}
  - start_run: {agent: echo, input: hi, as: run}
  - await_crash: {within: 1}
"""
    with pytest.raises(AssertionError) as err:
        run(stub, tmp_path, body, owner=owner, state_dir=tmp_path)
    assert "run-left-over" in str(err.value)
    assert "arm_crash" not in owner.actions


def test_crash_case_runs_its_steps_on_a_quiet_stack(stub, tmp_path):
    owner = StubOwner()
    body = HEAD + """\
steps:
  - arm_crash: {point: after_mcp_tool_call}
  - start_run: {agent: echo, input: hi, as: run}
  - await_crash: {within: 1}
  - wait: {run: run, status: [completed], within: 5}
"""
    run(stub, tmp_path, body, owner=owner, state_dir=tmp_path)
    assert owner.actions == ["ensure_started", "arm_crash", "await_crash"]


def test_tenant_isolation_flags_a_200(stub, tmp_path):
    stub.other_tenants_see_agents = True
    body = HEAD + "invariants: [tenant_isolation]\n"
    with pytest.raises(AssertionError) as err:
        run(stub, tmp_path, body)
    assert "/agents/a1" in str(err.value)
    stub.other_tenants_see_agents = False
    run(stub, tmp_path, body)  # a 404 for the other tenant passes


def test_unknown_reference_names_the_step(stub, tmp_path):
    body = HEAD + """\
steps:
  - start_run: {agent: nobody, input: hi, as: run}
"""
    from conformance_runner.cases import CaseError

    with pytest.raises(CaseError) as err:
        run(stub, tmp_path, body)
    assert "nobody" in str(err.value) and "steps[0]" in str(err.value)
