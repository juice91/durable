"""A cancelled run starts no new side effect (real worker, DBOS and Postgres).

The cancel is recorded from inside the step, immediately around its real reservation: the step has started, the
person cancels, then the step reaches the ledger (or has just left it). No timing is involved."""

from __future__ import annotations

import json
from typing import Any

import pytest
from eap_run_store import CANCEL_EVENT_KEY, PostgresSideEffectStore
from eap_schemas.tools import ToolDeclaration
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from worker_tests.conftest import APP_VERSION, enqueue_run, event_rows, ticket_spec, wait_terminal
from worker_tests.mcp_helpers import mcp_spec, register_mcp_server
from worker_tests.test_workflow_mcp_tool_step import publish, start
from worker_tests.test_workflow_run import _start
from worker_tests.tool_run_helpers import enqueue_tool_run
from worker_tests.workflow_run_helpers import agent_spec, cleanup_definitions, publish_agent

TOOL = "test.write"


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: Any = "model"


@pytest.fixture
def defs(worker, tenant):
    yield
    cleanup_definitions(worker.engine, tenant)


SENT: list[Any] = []


def _write(value: Any = "model") -> Any:
    SENT.append(value)
    return {"ok": True}


@pytest.fixture
def sent(worker, monkeypatch) -> list[Any]:
    """A registered tool with a side effect; the list holds what it actually sent."""
    SENT.clear()
    if TOOL not in worker.registry.tool_ids():
        worker.registry.register(
            ToolDeclaration(
                id=TOOL, title="Write", description="Sends the value", side_effect=True, external_idempotent=False,
                input_model=_Input,
            ),
            _write,
        )
    monkeypatch.setitem(worker.__dict__, "allowed_tools", frozenset(worker.registry.tool_ids()))
    return SENT


def record_cancel(worker, tenant: str, run_id: str) -> None:
    """The durable request alone: what POST /runs/{id}/cancel writes first."""
    worker.event_log.append(tenant, run_id, CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": "alice"})


def cancel(worker, tenant: str, run_id: str) -> None:
    """The request and the terminal write, as POST /runs/{id}/cancel does them (the DBOS cascade aside)."""
    record_cancel(worker, tenant, run_id)
    worker.run_store.cancel_run_tree(tenant, run_id)


def cancel_at_reservation(monkeypatch, worker, tenant: str, *, how=cancel, after: bool = False) -> list[str]:
    """Run `how` around the first reservation asked for (before it, or `after` it); returns the keys asked for."""
    original = PostgresSideEffectStore.reserve
    keys: list[str] = []

    def reserve(self, key):
        keys.append(key)
        run_id = key.split(":")[0]
        if len(keys) > 1:
            return original(self, key)
        if not after:
            how(worker, tenant, run_id)
        answer = original(self, key)
        if after:
            how(worker, tenant, run_id)
        return answer

    monkeypatch.setattr(PostgresSideEffectStore, "reserve", reserve)
    return keys


def rows(worker, tenant: str) -> list[tuple[str, str]]:
    with worker.engine.connect() as conn:
        found = conn.execute(text("SELECT key, state FROM side_effects WHERE tenant_id = :t ORDER BY key"), {"t": tenant})
        return [(r.key, r.state) for r in found]


def end_of(worker, run_id) -> dict[str, Any]:
    (data,) = [d for _s, key, _t, d in event_rows(worker.engine, run_id) if key == "end"]
    return data


def assert_cancelled(worker, tenant: str, run_id) -> None:
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "failed", run["error"]
    assert run["error"].startswith("RunCancelled: ")
    assert end_of(worker, run_id)["error_code"] == "run_cancelled"


def _step(sid: str, nxt: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"id": sid, "type": "tool", "tool_id": TOOL, "input": {"value": sid}, "next": nxt, **extra}


def _spec(*steps: dict[str, Any]) -> dict[str, Any]:
    return {"name": "Cancel", "input_schema": {"type": "object"}, "start": steps[0]["id"], "steps": list(steps)}


# `cancel` also writes the terminal state; `record_cancel` leaves the worker to end the run itself.
BOTH = pytest.mark.parametrize("how", [cancel, record_cancel], ids=["finished", "recorded"])


@BOTH
def test_cancel_first_means_no_call(worker, client, tenant, defs, sent, monkeypatch, how):
    keys = cancel_at_reservation(monkeypatch, worker, tenant, how=how)
    _, run_id = _start(worker, client, tenant, _spec(_step("send")), {})
    assert_cancelled(worker, tenant, run_id)
    assert keys == [f"{run_id}:send"]
    assert sent == [] and rows(worker, tenant) == []


def test_reservation_first_leaves_an_open_write(worker, client, tenant, defs, sent, monkeypatch):
    cancel_at_reservation(monkeypatch, worker, tenant, after=True)
    _, run_id = _start(worker, client, tenant, _spec(_step("send")), {})
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "needs_attention"
    assert end_of(worker, run_id)["unknown_side_effect"] == f"{run_id}:send"


@BOTH
def test_on_error_continue_does_not_keep_the_refusal(worker, client, tenant, defs, sent, monkeypatch, how):
    cancel_at_reservation(monkeypatch, worker, tenant, how=how)
    spec = _spec(_step("send", "again", on_error="continue"), _step("again"))
    _, run_id = _start(worker, client, tenant, spec, {})
    assert_cancelled(worker, tenant, run_id)
    keys = [k for _, k, _, _ in event_rows(worker.engine, run_id)]
    assert "step:again:started" not in keys and "step:send:completed" not in keys
    assert sent == []


def test_a_foreach_that_collects_item_errors_stops(worker, client, tenant, defs, sent, monkeypatch):
    keys = cancel_at_reservation(monkeypatch, worker, tenant, how=record_cancel)
    body = {**_step("send"), "input": {"value": {"$ref": "loop.each.item"}}}
    each = {"id": "each", "type": "foreach", "items": {"$ref": "input.items"}, "max_items": 3,
            "on_item_error": "collect", "body": {"start": "send", "steps": [body]}}
    _, run_id = _start(worker, client, tenant, _spec(each), {"items": [1, 2, 3]})
    assert_cancelled(worker, tenant, run_id)
    assert len(keys) == 1 and sent == []


@BOTH
def test_agent_builtin_tool(worker, client, tenant, sent, monkeypatch, how):
    keys = cancel_at_reservation(monkeypatch, worker, tenant, how=how)
    run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=agent_spec("first-tool", (TOOL,)),
                         input_text="write it", app_version=APP_VERSION)
    assert_cancelled(worker, tenant, run_id)
    assert len(keys) == 1 and sent == [] and rows(worker, tenant) == []


def test_agent_tool_that_reserves_its_own_key(worker, client, tenant, monkeypatch):
    cancel_at_reservation(monkeypatch, worker, tenant, how=record_cancel)
    run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=ticket_spec(), input_text="printer",
                         app_version=APP_VERSION)
    assert_cancelled(worker, tenant, run_id)
    assert worker.tickets.call_count(tenant, f"{run_id}:") == 0 and rows(worker, tenant) == []


def test_a_cancelled_workflow_refuses_its_agent_steps_write_before_the_child_is_ended(
    worker, client, tenant, defs, monkeypatch
):
    """The cancel is on the workflow run only, as it is until the cascade reaches the child."""
    def on_parent(worker, tenant, child):
        record_cancel(worker, tenant, worker.run_store.get_run(tenant, child)["parent_run_id"])

    keys = cancel_at_reservation(monkeypatch, worker, tenant, how=on_parent)
    agent_id = publish_agent(worker.engine, tenant, agent_spec("ticket", ("tickets.create",)))
    spec = _spec({"id": "ask", "type": "agent", "agent_id": agent_id, "input": {"prompt": "printer"}, "next": None})
    _, run_id = _start(worker, client, tenant, spec, {})
    assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "failed"
    child = keys[0].split(":")[0]
    assert child != str(run_id)
    assert_cancelled(worker, tenant, child)
    assert worker.tickets.call_count(tenant, f"{child}:") == 0 and rows(worker, tenant) == []


@BOTH
def test_workflow_mcp_step(worker, client, tenant, defs, mcp_env, local_mcp_server, monkeypatch, how):
    ids = publish(worker, tenant, local_mcp_server)
    cancel_at_reservation(monkeypatch, worker, tenant, how=how)
    run_id = start(worker, client, tenant, ids)
    assert_cancelled(worker, tenant, run_id)
    assert local_mcp_server.call_count() == 0 and rows(worker, tenant) == []


@BOTH
def test_agent_mcp_tool(worker, client, tenant, defs, mcp_env, local_mcp_server, monkeypatch, how):
    register_mcp_server(worker.engine, tenant, "orders", local_mcp_server.url)
    cancel_at_reservation(monkeypatch, worker, tenant, how=how)
    prompt = json.dumps({"tool": "mcp__orders__cancel_order", "args": {"order_id": "A-1"}})
    run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=mcp_spec(("orders", "cancel_order")),
                         input_text=prompt, app_version=APP_VERSION)
    assert_cancelled(worker, tenant, run_id)
    assert local_mcp_server.call_count() == 0 and rows(worker, tenant) == []


def _ticket_tool_run(worker, client, tenant):
    return enqueue_tool_run(client, worker.run_store, tenant_id=tenant, tool_id="tickets.create",
                            args={"title": "Printer", "body": "on fire"}, app_version=APP_VERSION)


@BOTH
def test_tool_test_run(worker, client, tenant, monkeypatch, how):
    cancel_at_reservation(monkeypatch, worker, tenant, how=how)
    run_id = _ticket_tool_run(worker, client, tenant)
    assert_cancelled(worker, tenant, run_id)
    assert worker.tickets.call_count(tenant, f"{run_id}:") == 0 and rows(worker, tenant) == []


def test_a_call_admitted_by_its_first_reservation_is_not_refused_at_its_second(worker, client, tenant, monkeypatch):
    """tickets.create reserves a key of its own below the guard's: one call, one decision."""
    keys = cancel_at_reservation(monkeypatch, worker, tenant, how=record_cancel, after=True)
    run_id = _ticket_tool_run(worker, client, tenant)
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    assert len(keys) == 2 and worker.tickets.call_count(tenant, f"{run_id}:") == 1
    assert [state for _key, state in rows(worker, tenant)] == ["completed", "completed"]
