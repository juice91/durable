"""`platform_reads.get_run`: the step list built from a real event log, with the keys and types the worker writes."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from eap_run_store import EvalStore, EventLog, RunStore, platform_reads
from eap_schemas import RUN_KINDS


@pytest.fixture
def tenant(engine):
    tenant_id = f"test_tenant_{uuid4().hex[:8]}"
    yield tenant_id
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM execution_events WHERE tenant_id = :t"), {"t": tenant_id})
        for table in ("runs", "eval_cases", "eval_suites"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant_id})


@pytest.fixture
def run_id(engine, tenant):
    run_id = uuid4()
    RunStore(engine).create_workflow_run(tenant, uuid4(), 1, "{}", run_id)
    return run_id


def _steps(engine, tenant, run_id) -> dict[str, dict]:
    return {s["id"]: s for s in platform_reads.get_run(engine, tenant, str(run_id))["steps"]}


def test_get_run_reports_each_step_status_and_output(engine, tenant, run_id):
    log = EventLog(engine)
    log.append(tenant, run_id, "start", "run_started", {})
    log.append(tenant, run_id, "step:fetch:started", "step_started", {"step_id": "fetch", "step_type": "tool"})
    log.append(tenant, run_id, "step:fetch:completed", "step_completed",
               {"step_id": "fetch", "output": {"title": "Hello", "token": "fake-token-value"}})
    log.append(tenant, run_id, "step:post:started", "step_started", {"step_id": "post", "step_type": "tool"})
    log.append(tenant, run_id, "step:post:failed", "step_failed",
               {"step_id": "post", "status": "failed", "error": "HTTP 500", "error_code": "tool_failed"})
    log.append(tenant, run_id, "end", "run_failed", {"error": "HTTP 500"})

    steps = _steps(engine, tenant, run_id)

    assert [(i, s["status"]) for i, s in steps.items()] == [("fetch", "completed"), ("post", "failed")]
    assert "Hello" in steps["fetch"]["output_preview"]
    assert "fake-token-value" not in steps["fetch"]["output_preview"]
    assert "output_preview" not in steps["post"]


def test_get_run_reports_open_steps(engine, tenant, run_id):
    log = EventLog(engine)
    for step_id, phase, event_type in (
        ("work", None, None),
        ("check", "waiting", "step_waiting"),
        ("nap", "sleeping", "step_sleeping"),
        ("approved", "decision", "step_approved"),
    ):
        log.append(tenant, run_id, f"step:{step_id}:started", "step_started", {"step_id": step_id})
        if event_type == "step_approved":
            log.append(tenant, run_id, f"step:{step_id}:waiting", "step_waiting", {"step_id": step_id})
        if event_type:
            log.append(tenant, run_id, f"step:{step_id}:{phase}", event_type, {"step_id": step_id})
    # A reminder says nothing about the step's status: it stays waiting.
    log.append(tenant, run_id, "step:check:reminder", "step_reminder", {"step_id": "check"})

    assert {i: s["status"] for i, s in _steps(engine, tenant, run_id).items()} == {
        "work": "running", "check": "waiting", "nap": "waiting", "approved": "running",
    }


@pytest.mark.parametrize(("last", "expected"), [("step_completed", "failed"), (None, "running")])
def test_get_run_rolls_a_loop_body_step_up_over_its_iterations(engine, tenant, run_id, last, expected):
    """One entry per step id: an open iteration wins, then a failed one, however the iterations interleave."""
    log = EventLog(engine)

    def event(index: int, phase: str, event_type: str) -> None:
        log.append(tenant, run_id, f"loop:each.{index}:step:body:{phase}", event_type,
                   {"step_id": "body", "scope": [{"loop": "each", "index": index}]})

    event(0, "started", "step_started")
    event(0, "failed", "step_failed")
    event(1, "started", "step_started")
    if last:
        event(1, "completed", last)

    assert _steps(engine, tenant, run_id)["body"]["status"] == expected


def test_get_run_does_not_hide_an_event_read_failure(engine, tenant, run_id, monkeypatch):
    def boom(*_args, **_kwargs):
        raise OperationalError("SELECT", {}, Exception("connection lost"))

    monkeypatch.setattr(EventLog, "list_root_events", boom)

    with pytest.raises(OperationalError):
        platform_reads.get_run(engine, tenant, str(run_id))


@pytest.mark.parametrize("reader", [platform_reads.list_recent_runs, platform_reads.list_runs_with_previews])
def test_run_lists_filter_by_every_run_kind(engine, tenant, run_id, reader):
    suites = EvalStore(engine)
    suite = suites.create_suite(tenant, "ag", "suite", evaluators=({"kind": "equals_expected"},))
    suites.add_case(tenant, suite.id, {"name": "c", "input": "hi", "expected_output": "hi"})
    eval_run = uuid4()
    RunStore(engine).create_eval_run(tenant, "ag", 1, suite.id, suites.snapshot(tenant, suite.id).canonical_json(), eval_run)
    for kind in RUN_KINDS:
        found = [item["run_id"] for item in reader(engine, tenant, kind=kind)["items"]]
        assert found == {"workflow": [str(run_id)], "eval": [str(eval_run)]}.get(kind, []), kind


@pytest.mark.parametrize("reader", ["get_run", "list_runs"])
def test_a_stored_json_string_is_masked_in_values_and_previews(engine, tenant, run_id, reader):
    """`runs.input` and `runs.output` are text columns: JSON stored in them is read back masked."""
    stored_input = '{"user": "ann", "password": "fake-input-password", "auth": "secret:login-name"}'
    stored_output = '{"api_key": "fake-output-key", "note": "done"}'
    with engine.begin() as conn:
        conn.execute(text("UPDATE runs SET input = :i, output = :o WHERE tenant_id = :t AND id = :r"),
                     {"i": stored_input, "o": stored_output, "t": tenant, "r": str(run_id)})

    if reader == "get_run":
        view = platform_reads.get_run(engine, tenant, str(run_id))
        shown = [view["input"], view["input_preview"], view["output"], view["output_preview"]]
    else:
        (item,) = platform_reads.list_runs_with_previews(engine, tenant)["items"]
        shown = [item["output_preview"]]

    for value in shown:
        assert "<REDACTED>" in value
        for hidden in ("fake-input-password", "fake-output-key", "login-name"):
            assert hidden not in value
    assert "done" in shown[-1]


def test_the_secret_reference_syntax_matches_the_shared_name_pattern():
    from eap_schemas.secrets import SECRET_NAME_PATTERN, SECRET_REF_PREFIX
    from eap_secrets.redaction import SECRET_REFERENCE

    assert SECRET_REFERENCE.pattern.endswith(SECRET_REF_PREFIX + SECRET_NAME_PATTERN[1:-1])
