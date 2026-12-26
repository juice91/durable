"""Running one case: setup, steps, expectations, invariants and cleanup, all over HTTP.

The runner owns the worker only for crash cases (serial pass). `run.sh` owns it in the parallel pass.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from conformance_runner.cases import Case, CaseError, Step, interpolate, load_event_types
from conformance_runner.client import ApiClient
from conformance_runner.matchers import (
    SseFrame,
    check_ends_once,
    check_event_integrity,
    check_sse_replay,
    match_story,
    subset_match,
)
from conformance_runner.target import Target

DEFAULT_WITHIN = 120.0
TERMINAL = {"completed", "failed", "cancelled", "skipped"}
SETTLED = TERMINAL | {"needs_attention"}
EVENT_TYPES_FILE = Path(__file__).resolve().parents[2] / "event-types.yaml"


class CaseRun:
    """The state of one case while it runs."""

    def __init__(self, case: Case, target: Target, client: ApiClient, owner: Any, fake: Any, state_dir: Path | None):
        self.case, self.target, self.owner, self.fake = case, target, owner, fake
        self.tenant = f"conf{uuid.uuid4().hex[:12]}"
        self.case_run_id = uuid.uuid4().hex
        self.client = client.as_tenant(self.tenant)
        self.state_dir = state_dir
        self.scope: dict[str, Any] = {"tenant": self.tenant, "case_run_id": self.case_run_id}
        if fake is not None:
            self.scope["fake_url"] = fake.url
        self.runs: list[str] = []
        self.created: dict[str, list[str]] = {"agents": [], "workflows": [], "mcp-servers": []}
        self.where = ""

    # ------------------------------------------------------------------ helpers

    def fail(self, message: str) -> None:
        raise AssertionError(message)

    def sub(self, value: Any) -> Any:
        return interpolate(value, self.scope, path=self.case.path, where=self.where)

    def api(self, method: str, path: str, *, json: Any = None, expect: set[int] | None = None, headers=None):
        response = self.client.request(method, path, json=json, headers=headers)
        if expect is not None and response.status_code not in expect:
            self.fail(f"{method} {path} answered {response.status_code}, expected {sorted(expect)}: {response.text[:400]}")
        return response

    def entity_id(self, ref: str) -> str:
        """The id behind a name stored by `as` or by a setup step."""
        value = self.scope.get(ref)
        if value is None:
            raise CaseError(self.case.path, self.where, f"`{ref}` is not defined here (defined: {', '.join(sorted(self.scope))})")
        if isinstance(value, dict):
            for key in ("id", "run_id", "workflow_id", "agent_id"):
                if value.get(key):
                    return str(value[key])
            self.fail(f"`{ref}` has no id: {value!r}")
        return str(value)

    def track_run(self, run_id: str) -> None:
        if run_id not in self.runs:
            self.runs.append(run_id)

    def run_status(self, run_id: str) -> str:
        response = self.api("GET", f"/runs/{run_id}")
        if response.status_code != 200:
            self.fail(f"GET /runs/{run_id} answered {response.status_code}: {response.text[:300]}")
        return str(response.json().get("status"))

    # ------------------------------------------------------------------ setup steps

    def do_agent(self, args: dict[str, Any]) -> None:
        created = self.api("POST", "/agents", json={"spec": self.sub(args["spec"])}, expect={201}).json()
        self.created["agents"].append(created["id"])
        if args.get("publish"):
            self.api("POST", f"/agents/{created['id']}/versions", json={}, expect={201})
        self.scope[args["name"]] = created

    def do_workflow(self, args: dict[str, Any]) -> None:
        created = self.api("POST", "/workflows", json={"spec": self.sub(args["spec"])}, expect={201}).json()
        self.created["workflows"].append(created["id"])
        if args.get("publish"):
            self.api("POST", f"/workflows/{created['id']}/versions", json={}, expect={201})
        self.scope[args["name"]] = created

    def do_mcp_server(self, args: dict[str, Any]) -> None:
        if self.fake is None:
            self.fail("the fake MCP server is not running")
        body = {"name": args["name"], "url": self.fake.url, "headers": {"X-Conformance-Case": self.case_run_id}}
        created = self.api("POST", "/mcp-servers", json=body, expect={201}).json()
        self.created["mcp-servers"].append(created["id"])
        self.scope[args["name"]] = created

    # ------------------------------------------------------------------ run steps

    def do_request(self, args: dict[str, Any]) -> None:
        args = self.sub(args)
        response = self.api(args["method"], args["path"], json=args.get("json"), headers=args.get("headers"))
        if "expect_status" in args and response.status_code != args["expect_status"]:
            self.fail(f"{args['method']} {args['path']} answered {response.status_code}, expected "
                      f"{args['expect_status']}: {response.text[:400]}")
        try:
            body = response.json()
        except ValueError:
            body = None
        if "expect_json" in args:
            subset_match(body, args["expect_json"], "json")
        if "expect_headers" in args:
            actual = {k.lower(): v for k, v in response.headers.items()}
            for name, expected in args["expect_headers"].items():
                if actual.get(name.lower()) != expected:
                    self.fail(f"header {name}: expected {expected!r}, got {actual.get(name.lower())!r}")
        if "as" in args:
            stored = dict(body) if isinstance(body, dict) else {"body": body}
            stored["status_code"] = response.status_code
            self.scope[args["as"]] = stored

    def do_start_run(self, args: dict[str, Any]) -> None:
        args = self.sub(args)
        run_id = str(uuid.uuid4())
        if "workflow" in args:
            workflow = self.entity_id(args["workflow"])
            body: dict[str, Any] = {"run_id": run_id, "input": args.get("input") or {}}
            if args.get("version") is not None:
                body["version"] = args["version"]
            response = self.api("POST", f"/workflows/{workflow}/runs", json=body)
            expected = {args.get("expect_status", 202)}
        else:
            agent = self.entity_id(args["agent"])
            prompt = args.get("input", "")
            body = {"run_id": run_id, "input": prompt if isinstance(prompt, str) else json.dumps(prompt),
                    "version": args.get("version")}
            response = self.api("POST", f"/agents/{agent}/runs", json=body)
            expected = {args.get("expect_status", 201)}
        self.track_run(run_id)  # tracked first: a refused start still leaves nothing running
        if response.status_code not in expected:
            self.fail(f"starting the run answered {response.status_code}, expected {sorted(expected)}: {response.text[:400]}")
        self.scope[args["as"]] = {**response.json(), "id": run_id}

    def do_turn(self, args: dict[str, Any]) -> None:
        args = self.sub(args)
        agent = self.entity_id(args["agent"])
        name = args["conversation"]
        if name not in self.scope:
            self.scope[name] = self.api("POST", f"/agents/{agent}/conversations", json={}, expect={200, 201}).json()
        conversation = self.entity_id(name)
        run_id = str(uuid.uuid4())
        self.track_run(run_id)
        response = self.api("POST", f"/conversations/{conversation}/runs",
                            json={"run_id": run_id, "input": str(args.get("input", ""))}, expect={200, 201})
        self.scope[args["as"]] = {**response.json(), "id": run_id}

    def _step_path(self, args: dict[str, Any], action: str) -> str:
        return f"/workflows/runs/{self.entity_id(args['run'])}/steps/{self.sub(args['step'])}/{action}"

    def do_approve(self, args: dict[str, Any]) -> None:
        self.api("POST", self._step_path(args, "approve"), json={}, expect={200})

    def do_reject(self, args: dict[str, Any]) -> None:
        self.api("POST", self._step_path(args, "reject"), json={}, expect={200})

    def do_resume(self, args: dict[str, Any]) -> None:
        self.api("POST", self._step_path(args, "resume"), json={"data": self.sub(args.get("input") or {})}, expect={200})

    def do_cancel(self, args: dict[str, Any]) -> None:
        self.api("POST", f"/runs/{self.entity_id(args['run'])}/cancel", expect={202})

    def do_arm_crash(self, args: dict[str, Any]) -> None:
        self.owner.arm_crash(args["point"], args.get("event_key"))

    def do_await_crash(self, args: dict[str, Any]) -> None:
        self.owner.await_crash(float(args.get("within", DEFAULT_WITHIN)))

    def do_restart_worker(self, args: dict[str, Any]) -> None:
        self.owner.restart_worker()

    def do_wait(self, args: dict[str, Any]) -> None:
        run_id = self.entity_id(args["run"])
        within = float(args.get("within", DEFAULT_WITHIN))
        wanted_status = args.get("status")
        wanted_event = args.get("event")
        deadline = time.monotonic() + within
        status, events = "?", []
        while True:
            status = self.run_status(run_id)
            events = self.client.events(run_id)
            status_ok = wanted_status is None or status in wanted_status
            event_ok = wanted_event is None or any(_event_matches(wanted_event, e) for e in events)
            if status_ok and event_ok:
                return
            if wanted_event is None and status in TERMINAL and status not in (wanted_status or []):
                self.fail(f"wait: the run ended as {status!r}, which is not one of {wanted_status}\n{_tail(events)}")
            if time.monotonic() > deadline:
                self.fail(f"wait: not reached within {within:g} s (wanted status {wanted_status}, event {wanted_event}); "
                          f"the run is {status!r}\n{_tail(events)}")
            time.sleep(0.25)

    # ------------------------------------------------------------------ expectations

    def expect_run(self, spec: dict[str, Any]) -> None:
        run_id = self.entity_id(spec["run"])
        body = self.api("GET", f"/runs/{run_id}", expect={200}).json()
        if "status" in spec and body.get("status") != spec["status"]:
            self.fail(f"run {spec['run']}: status is {body.get('status')!r}, expected {spec['status']!r}")
        if "fields" in spec:
            subset_match(body, self.sub(spec["fields"]), "run")

    def expect_events(self, spec: dict[str, Any]) -> None:
        match_story(self.client.events(self.entity_id(spec["run"])), spec["story"])

    def expect_sse(self, spec: dict[str, Any]) -> None:
        run_id = self.entity_id(spec["run"])
        frames = self.client.sse(run_id, after_seq=spec.get("after_seq"))
        if "story" in spec:
            match_story([{"seq": f.id, "type": f.data.get("type", f.event), "data": f.data.get("data") or {}}
                         for f in frames if f.id is not None], spec["story"])

    def expect_fake_calls(self, counts: dict[str, int]) -> None:
        if self.fake is None:
            self.fail("fake_calls needs the fake MCP server")
        made: dict[str, int] = {}
        for call in self.fake.calls(self.case_run_id):
            made[call["tool"]] = made.get(call["tool"], 0) + 1
        expected = {tool: int(n) for tool, n in counts.items()}
        for tool in sorted(set(made) | set(expected)):
            if made.get(tool, 0) != expected.get(tool, 0):
                self.fail(f"fake_calls: {tool} was called {made.get(tool, 0)} times, expected {expected.get(tool, 0)} "
                          f"(all calls: {made})")

    # ------------------------------------------------------------------ invariants

    def invariant_event_integrity(self) -> None:
        for run_id in self.runs:
            _in_run(run_id, check_event_integrity, self.client.events(run_id))

    def invariant_ends_once(self) -> None:
        types = load_event_types(EVENT_TYPES_FILE)
        for run_id in self.runs:
            _in_run(run_id, check_ends_once, self.client.events(run_id), types)

    def invariant_sse_replay(self) -> None:
        for run_id in self.runs:
            stored = self.client.events(run_id)
            last = stored[-1]["seq"] if stored else -1
            points = sorted({-1, 0, last // 2, last - 1, last} & set(range(-1, last + 1)))
            by_after = {a: self.client.sse(run_id, after_seq=a) for a in points}
            _in_run(run_id, check_sse_replay, stored, by_after)
            by_header = {a: self.client.sse(run_id, last_event_id=a) for a in points if a >= 0}
            _in_run(run_id, check_sse_replay, stored, by_header)

    def invariant_tenant_isolation(self) -> None:
        other = self.client.as_tenant(f"conf{uuid.uuid4().hex[:12]}")
        paths = [f"/agents/{i}" for i in self.created["agents"]] + [f"/workflows/{i}" for i in self.created["workflows"]]
        paths += [f"/mcp-servers/{i}" for i in self.created["mcp-servers"]] + [f"/runs/{i}" for i in self.runs]
        for path in paths:
            status = other.request("GET", path).status_code
            if status != 404:
                self.fail(f"tenant_isolation: another tenant got {status} (expected 404) for GET {path}")

    # ------------------------------------------------------------------ cleanup

    def cleanup(self) -> None:
        """Cancel runs that have not ended, wait for them, delete schedules, archive webhook triggers."""
        problems: list[str] = []
        for run_id in self.runs:
            try:
                if self.run_status(run_id) not in SETTLED:
                    response = self.client.request("POST", f"/runs/{run_id}/cancel")
                    if response.status_code not in (202, 404, 409):
                        problems.append(f"cancel {run_id} answered {response.status_code}")
            except AssertionError as exc:
                problems.append(str(exc))
        deadline = time.monotonic() + 60
        for run_id in self.runs:
            while time.monotonic() < deadline:
                try:
                    if self.run_status(run_id) in SETTLED:
                        break
                except AssertionError:
                    break
                time.sleep(0.25)
            else:
                problems.append(f"run {run_id} did not end after cancel")
        for listing, delete in (("/workflows/schedules", "DELETE /workflows/schedules/{}"),
                                ("/webhook-triggers", "POST /webhook-triggers/{}/archive")):
            try:
                response = self.client.request("GET", listing)
                items = response.json() if response.status_code == 200 else []
                items = items.get("items", items) if isinstance(items, dict) else items
                for item in items or []:
                    method, path = delete.format(item["id"]).split(" ", 1)
                    self.client.request(method, path)
            except (ValueError, KeyError, TypeError):
                continue
        if problems:
            raise AssertionError("cleanup: " + "; ".join(problems))

    # ------------------------------------------------------------------ driver

    def quiet_check(self) -> None:
        """Before a crash case no tenant of this suite may have a run in progress: an unfiltered crash point would
        trip on it first."""
        tenants = set(_read_tenants(self.state_dir))
        for tenant in sorted(tenants):
            other = self.client.as_tenant(tenant)
            response = other.request("GET", "/runs?status=queued&status=running&limit=5")
            if response.status_code != 200:
                continue
            body = response.json()
            items = body.get("items", body) if isinstance(body, dict) else body
            if items:
                self.fail(f"quiet check: tenant {tenant} still has run {items[0].get('run_id') or items[0].get('id')} "
                          f"in progress ({items[0].get('status')}); a crash case needs a quiet stack")

    def execute(self) -> None:
        case = self.case
        _record_tenant(self.state_dir, self.tenant)
        if case.crash:
            self.owner.ensure_started()  # skips when the target cannot restart processes
            self.quiet_check()
        failure: BaseException | None = None
        try:
            for phase, steps, dispatch in (("setup", case.setup, SETUP_DISPATCH), ("steps", case.steps, STEP_DISPATCH)):
                for index, step in enumerate(steps):
                    self.where = f"{phase}[{index}].{step.name}"
                    try:
                        getattr(self, dispatch[step.name])(step.args)
                    except AssertionError as exc:
                        raise AssertionError(f"{self.where}: {exc}") from None
            self.check_expect()
            for name in case.invariants:
                self.where = f"invariants.{name}"
                try:
                    getattr(self, f"invariant_{name}")()
                except AssertionError as exc:
                    raise AssertionError(f"{name}: {exc}") from None
        except BaseException as exc:
            failure = exc
            raise
        finally:
            try:
                if case.crash and getattr(self.owner, "armed", False):
                    self.owner.restart_worker()  # never leave a worker armed for the next case
                self.cleanup()
            except AssertionError:
                if failure is None:
                    raise

    def check_expect(self) -> None:
        for block, value in self.case.expect.items():
            self.where = f"expect.{block}"
            entries = value if isinstance(value, list) else [value]
            try:
                for entry in entries:
                    if block == "run":
                        self.expect_run(entry)
                    elif block == "events":
                        self.expect_events(entry)
                    elif block == "sse":
                        self.expect_sse(entry)
                    elif block == "fake_calls":
                        self.expect_fake_calls(entry)
            except AssertionError as exc:
                raise AssertionError(f"{self.where}: {exc}") from None


SETUP_DISPATCH = {"agent": "do_agent", "workflow": "do_workflow", "mcp_server": "do_mcp_server"}
STEP_DISPATCH = {
    "request": "do_request", "start_run": "do_start_run", "turn": "do_turn", "approve": "do_approve",
    "reject": "do_reject", "resume": "do_resume", "arm_crash": "do_arm_crash", "await_crash": "do_await_crash",
    "restart_worker": "do_restart_worker", "wait": "do_wait", "cancel": "do_cancel",
}


def _in_run(run_id: str, check, *args) -> None:
    try:
        check(*args)
    except AssertionError as exc:
        raise AssertionError(f"run {run_id}: {exc}") from None


def _event_matches(item: str, event: dict[str, Any]) -> bool:
    kind, _, step_id = item.partition(":")
    return event["type"] == kind and (not step_id or (event.get("data") or {}).get("step_id") == step_id)


def _tail(events: list[dict[str, Any]]) -> str:
    names = [e["type"] + (f":{e['data']['step_id']}" if (e.get("data") or {}).get("step_id") else "") for e in events]
    return f"  last {min(10, len(names))} event types: {names[-10:]}"


_tenant_lock = threading.Lock()


def _record_tenant(state_dir: Path | None, tenant: str) -> None:
    if state_dir is None:
        return
    state_dir.mkdir(parents=True, exist_ok=True)
    with _tenant_lock, open(state_dir / "tenants.txt", "a") as handle:
        handle.write(tenant + "\n")


def _read_tenants(state_dir: Path | None) -> list[str]:
    if state_dir is None or not (state_dir / "tenants.txt").exists():
        return []
    return [line.strip() for line in (state_dir / "tenants.txt").read_text().splitlines() if line.strip()]


def run_case(case: Case, target: Target, owner: Any, fake: Any, *, client: ApiClient | None = None,
             state_dir: Path | None = None) -> None:
    client = client or ApiClient(target.base_url, target.auth_header, target.auth_for)
    CaseRun(case, target, client, owner, fake, state_dir).execute()


# ---------------------------------------------------------------------- the session: target, owner and fake server


class Runtime:
    """What a pytest session shares between cases: the target, the fake server and (crash pass) the owner."""

    def __init__(self, config: pytest.Config) -> None:
        from conformance_runner.target import load_target

        target_path = config.getoption("target", default=None)
        if not target_path:
            raise pytest.UsageError("conformance: pass --target <target file> (for example conformance/targets/python-dev.yaml)")
        self.config = config
        self.target = load_target(Path(target_path), os.environ)
        self.state_dir = Path(config.getoption("conformance_dir", default=None) or config.rootpath / ".dev" / "conformance")
        self._owner = None
        self._fake = None
        self._lock = threading.Lock()

    @property
    def owner(self):
        with self._lock:
            if self._owner is None:
                from conformance_runner.processes import ProcessOwner

                self._owner = ProcessOwner(self.target, self.state_dir)
            return self._owner

    @property
    def fake(self):
        with self._lock:
            if self._fake is None:
                from conformance_runner.fake_mcp import FakeMcp

                self._fake = FakeMcp()
                self._fake.__enter__()
            return self._fake

    def close(self) -> None:
        if self._owner is not None:
            self._owner.close()
        if self._fake is not None:
            self._fake.__exit__(None, None, None)


_RUNTIME_KEY = pytest.StashKey[Runtime]()


def run_case_in_session(case: Case, config: pytest.Config) -> None:
    runtime = config.stash.get(_RUNTIME_KEY, None)
    if runtime is None:
        runtime = config.stash[_RUNTIME_KEY] = Runtime(config)
        config.add_cleanup(runtime.close)
    uses_fake = any(s.name == "mcp_server" for s in case.setup) or "fake_calls" in case.expect
    run_case(case, runtime.target, runtime.owner if case.crash else None, runtime.fake if uses_fake else None,
             state_dir=runtime.state_dir)
