"""A retry of a finished run answers the recorded run and hands nothing to the worker.

Enqueuing the id again used to be harmless (DBOS attaches to the existing workflow). Once workflow history is
deleted (EAP_DBOS_HISTORY_RETENTION_DAYS) there is nothing to attach to, so the same enqueue would start a new
workflow and run the finished run again: model calls, tool side effects and all.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from eap_run_store import ENQUEUE_FAILED_ERROR

from .run_helpers import requires_pg
from .test_agui8_workflow_endpoints import (  # noqa: F401 - fixtures and helpers
    ag, body, check, publish, script, tenant, wf_url,
)
from .test_agui8_workflow_endpoints import post as ag_post
from .conftest import get_auth_header
from .test_evals_api import _agent, _suite, api, fake  # noqa: F401 - fixtures
from .test_runs import (  # noqa: F401 - fixtures
    deltas, fake_dbos, make_agent, pg, start, stream_settings, tenant_of,
)
from .test_workflow_runs_api import publish_demo

pytestmark = requires_pg

FINISHED = ("completed", "failed", "needs_attention", "skipped")


def finish(app, run_id: str, status: str, error: str | None = None) -> None:
    with app.state.database_engine.begin() as conn:
        conn.execute(text("UPDATE runs SET status = :s, error = :e WHERE id = :i"),
                     {"s": status, "e": error, "i": run_id})


@pytest.mark.parametrize("status", FINISHED)
def test_agent_run_retry_after_the_end_is_not_enqueued(pg, tenant_of, fake_dbos, status):
    client, app = pg
    _, headers = tenant_of()
    agent_id = make_agent(client, headers)
    run_id = str(uuid.uuid4())
    assert start(client, headers, agent_id, run_id).status_code == 201
    finish(app, run_id, status)

    again = start(client, headers, agent_id, run_id)

    assert again.status_code == 200 and again.json()["status"] == status
    assert len(fake_dbos.calls) == 1


def test_tool_run_retry_after_the_end_is_not_enqueued(pg, tenant_of, fake_dbos):
    client, app = pg
    _, headers = tenant_of()
    request = {"input": {"title": "a", "body": "b"}, "run_id": str(uuid.uuid4())}
    assert client.post("/api/v1/tools/tickets.create/runs", json=request, headers=headers).status_code == 202
    finish(app, request["run_id"], "completed")

    again = client.post("/api/v1/tools/tickets.create/runs", json=request, headers=headers)

    assert again.status_code == 202 and again.json()["status"] == "completed"
    assert len(fake_dbos.calls) == 1


def test_workflow_run_retry_after_the_end_is_not_enqueued(api, fake):
    client, app, tenant_of = api
    _, headers = tenant_of()
    workflow_id = publish_demo(client, headers)
    request = {"input": {"q": "hi"}, "run_id": str(uuid.uuid4())}
    url = f"/api/v1/workflows/{workflow_id}/runs"
    assert client.post(url, json=request, headers=headers).status_code == 202
    finish(app, request["run_id"], "failed", "boom")

    again = client.post(url, json=request, headers=headers)

    assert again.status_code == 202 and again.json()["status"] == "failed"
    assert len(fake.calls) == 1


def test_eval_run_retry_after_the_end_is_not_enqueued(api, fake):
    client, app, tenant_of = api
    _, headers = tenant_of()
    agent_id = _agent(client, headers)
    request = {"run_id": str(uuid.uuid4()), "suite_id": _suite(client, headers, agent_id)}
    url = f"/api/v1/agents/{agent_id}/evals/runs"
    assert client.post(url, json=request, headers=headers).status_code == 201
    finish(app, request["run_id"], "completed")

    again = client.post(url, json=request, headers=headers)

    assert again.status_code == 200 and again.json()["status"] == "completed"
    assert len(fake.calls) == 1


def test_a_failed_handoff_of_a_finished_looking_run_still_heals(pg, tenant_of, fake_dbos):
    client, app = pg
    _, headers = tenant_of()
    agent_id = make_agent(client, headers)
    run_id = str(uuid.uuid4())
    assert start(client, headers, agent_id, run_id).status_code == 201
    finish(app, run_id, "failed", ENQUEUE_FAILED_ERROR)

    again = start(client, headers, agent_id, run_id)

    assert again.status_code == 200 and again.json()["status"] == "queued"
    assert len(fake_dbos.calls) == 2


def test_ag_ui_workflow_resend_after_the_end_is_not_enqueued(ag, tenant, script):
    client, app = ag
    headers = get_auth_header(tenant, "alice")
    workflow_id = publish(client, headers, script)
    request = body("th-done", "r1", input={"q": "hi"})
    status, detail, _frames = ag_post(client, wf_url(workflow_id), request, headers)
    assert status == 200, detail
    with app.state.database_engine.connect() as conn:
        run_id = str(conn.execute(
            text("SELECT id FROM runs WHERE tenant_id = :t AND parent_run_id IS NULL AND kind = 'workflow'"),
            {"t": tenant},
        ).scalar_one())
    finish(app, run_id, "completed")
    enqueued = len(script.enqueues)

    status, detail, frames = ag_post(client, wf_url(workflow_id), request, headers)

    assert status == 200, detail
    check(frames)
    assert len(script.enqueues) == enqueued
