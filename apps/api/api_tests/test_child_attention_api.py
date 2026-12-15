"""`child_attention_run_id` on the run reads: GET /runs/{id}, GET /runs and the trace's run."""

from __future__ import annotations

import uuid

from eap_run_store import PostgresSideEffectStore, RunStore

from .run_helpers import requires_pg
from .test_runs import (  # noqa: F401 - fixtures
    _no_hang,
    deltas,
    fake_dbos,
    make_agent,
    pg,
    start,
    stream_settings,
    tenant_of,
)

pytestmark = requires_pg


def test_the_run_reads_name_a_child_run_that_needs_attention(pg, tenant_of):
    client, app = pg
    tenant, h = tenant_of()
    agent_id = make_agent(client, h)
    run_id, child = uuid.uuid4(), uuid.uuid4()
    assert start(client, h, agent_id, str(run_id)).status_code == 201
    engine = app.state.database_engine
    store = RunStore(engine)
    store.mark_running(tenant, run_id)
    store.create_child_agent_run(tenant, uuid.UUID(agent_id), 1, "hi", child, str(run_id), "call_1")
    store.mark_running(tenant, child)
    store.finish_with_end(tenant, run_id, "failed", None, "ToolError: the service is unavailable")

    def read(path: str) -> dict:
        response = client.get(f"/api/v1{path}", headers=h)
        assert response.status_code == 200, response.text
        return response.json()

    assert read(f"/runs/{run_id}")["child_attention_run_id"] is None  # the child is still running

    PostgresSideEffectStore(engine, tenant, run_id=None).reserve(f"{child}:tool")
    store.finish_with_end(tenant, child, "failed", None, "ToolError: the answer was lost")

    one = read(f"/runs/{run_id}")
    assert (one["status"], one["child_attention_run_id"]) == ("failed", str(child))
    assert [i["child_attention_run_id"] for i in read("/runs")["items"]] == [str(child)]
    assert read(f"/runs/{run_id}/trace")["run"]["child_attention_run_id"] == str(child)
    assert read(f"/runs/{child}")["child_attention_run_id"] is None
