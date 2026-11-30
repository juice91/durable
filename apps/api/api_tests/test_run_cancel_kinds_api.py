"""POST /runs/{run_id}/cancel for agent, tool and eval runs (design review DE-6): a chat turn can be stopped,
and the conversation takes the next message. A fake DBOS client inside the real DBOSRunLauncher; no worker."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from eap_api.ports import RunWaitTimeout
from eap_api.services.runs import RunService

from .run_helpers import hard_timeout, requires_pg
from .test_workflow_run_cancel_api import CancelClient, _events, _start
from .test_workflow_runs_api import AGENT_SPEC, api  # noqa: F401 - fixtures

pytestmark = requires_pg


@pytest.fixture(autouse=True)
def _no_hang():
    with hard_timeout(60):
        yield


@pytest.fixture
def fake() -> CancelClient:
    return CancelClient()


def _agent(client, headers) -> str:
    agent_id = client.post("/api/v1/agents", json={"spec": AGENT_SPEC}, headers=headers).json()["id"]
    assert client.post(f"/api/v1/agents/{agent_id}/versions", headers=headers).status_code == 201
    return agent_id


def _turn(client, headers, conversation_id: str, text_: str, run_id: str | None = None):
    return client.post(f"/api/v1/conversations/{conversation_id}/runs",
                       json={"input": text_, "run_id": run_id or str(uuid.uuid4())}, headers=headers)


def test_a_hung_chat_turn_is_stopped_and_the_conversation_takes_the_next_message(api, fake):  # noqa: F811
    client, app, tenant_of = api
    tenant, headers = tenant_of()
    agent_id = _agent(client, headers)
    conversation = client.post(f"/api/v1/agents/{agent_id}/conversations", json={}, headers=headers).json()["id"]
    run_id = str(uuid.uuid4())
    assert _turn(client, headers, conversation, "hello", run_id).status_code == 201
    app.state.run_stores[0].mark_running(tenant, uuid.UUID(run_id))
    assert _turn(client, headers, conversation, "are you there?").status_code == 409  # the turn is in progress

    r = client.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)
    assert r.status_code == 202, r.text
    assert r.json() == {
        "run_id": run_id, "kind": "agent", "status": "failed", "display_status": "failed",
        "error_code": "run_cancelled", "cancelled": True, "requested_by": "alice", "approvals_closed": 0,
    }
    assert fake.cancels == [(run_id, True)]
    assert [e["type"] for e in _events(client, run_id, headers)] == ["cancel_requested", "run_failed"]
    assert _turn(client, headers, conversation, "again").status_code == 201


def test_a_side_effect_in_flight_ends_the_turn_needs_attention(api, fake):  # noqa: F811
    client, app, tenant_of = api
    tenant, headers = tenant_of()
    agent_id = _agent(client, headers)
    run_store, _ = app.state.run_stores
    run_id = uuid.uuid4()
    run_store.create_run(tenant, uuid.UUID(agent_id), 1, "hi", run_id)
    run_store.mark_running(tenant, run_id)
    with app.state.database_engine.begin() as conn:
        conn.execute(text("INSERT INTO side_effects (key, tenant_id, state, created_at)"
                          " VALUES (:k, :t, 'reserved', now())"), {"k": f"{run_id}:call-1", "t": tenant})
    r = client.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)
    assert r.status_code == 202, r.text
    assert (r.json()["status"], r.json()["error_code"]) == ("needs_attention", "run_cancelled")
    assert run_store.get_run(tenant, run_id)["status"] == "needs_attention"


def test_tool_and_eval_runs_are_cancelled(api, fake):  # noqa: F811
    from eap_schemas.evals import EvalSuiteSnapshot

    client, app, tenant_of = api
    tenant, headers = tenant_of()
    agent_id = _agent(client, headers)
    run_store, _ = app.state.run_stores
    tool_run, eval_run, suite = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    run_store.create_tool_run(tenant, "clock.now", "{}", tool_run)
    snapshot = EvalSuiteSnapshot.model_validate({
        "suite_id": str(suite), "name": "s", "cases": [{"id": str(uuid.uuid4()), "name": "c", "input": "hi", "position": 0}],
    })
    run_store.create_eval_run(tenant, uuid.UUID(agent_id), 1, suite, snapshot.canonical_json(), eval_run)
    for run_id, kind in ((tool_run, "tool"), (eval_run, "eval")):
        r = client.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)
        assert r.status_code == 202, r.text
        assert (r.json()["kind"], r.json()["status"], r.json()["cancelled"]) == (kind, "failed", True)
    assert fake.cancels == [(str(tool_run), True), (str(eval_run), True)]


def test_a_child_run_is_cancelled_only_with_its_parent_and_a_stranger_gets_404(api, fake):  # noqa: F811
    client, app, tenant_of = api
    tenant, headers = tenant_of()
    _, other = tenant_of()
    run_store, _ = app.state.run_stores
    parent = _start(client, headers)
    with app.state.database_engine.connect() as conn:
        agent_id = conn.execute(text("SELECT id FROM agents WHERE tenant_id = :t"), {"t": tenant}).scalar_one()
    child, root = uuid.uuid4(), uuid.uuid4()
    run_store.create_child_agent_run(tenant, agent_id, 1, "hi", child, parent, "ask")
    run_store.create_run(tenant, uuid.UUID(str(agent_id)), 1, "hi", root)
    r = client.post(f"/api/v1/runs/{child}/cancel", headers=headers)
    assert r.status_code == 409, r.text
    assert r.json() == {"detail": "a child run is cancelled with its parent run", "code": "cancel_not_supported"}
    assert client.post(f"/api/v1/runs/{root}/cancel", headers=other).status_code == 404
    assert fake.cancels == [] and run_store.get_run(tenant, root)["status"] == "queued"


def test_an_abandoned_wait_cancels_through_the_same_durable_path(api, fake):  # noqa: F811
    client, app, tenant_of = api
    tenant, headers = tenant_of()
    agent_id = _agent(client, headers)
    run_store, event_log = app.state.run_stores
    run_id = uuid.uuid4()
    run_store.create_run(tenant, uuid.UUID(agent_id), 1, "hi", run_id)
    from eap_api.launcher import DBOSRunLauncher, LauncherSettings

    launcher = DBOSRunLauncher(LauncherSettings("postgresql://unused/x", "dbos", "m1-test"), client=fake)
    with Session(app.state.database_engine) as db:
        service = RunService(db, run_store, event_log, launcher)
        with pytest.raises(RunWaitTimeout):
            asyncio.run(service.wait_for_run(tenant, run_id, timeout=0, poll_interval=0))
    assert fake.cancels == [(str(run_id), True)]
    events: list[dict[str, Any]] = _events(client, str(run_id), headers)
    assert [(e["type"], e["data"].get("requested_by")) for e in events] == [
        ("cancel_requested", "system:wait_timeout"), ("run_failed", None)]
