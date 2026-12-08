"""The bounded reads behind diagnosing a run: a page of its event log, and the names of the agents and workflows of a
list of runs. Both are tenant-scoped."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import text

from eap_run_store import EventLog, RunStore


@pytest.fixture
def tenant(engine):
    tenant_id = f"test_tenant_{uuid4().hex[:8]}"
    yield tenant_id
    with engine.begin() as conn:
        conn.execute(
            text("DELETE FROM execution_events WHERE run_id IN (SELECT id FROM runs WHERE tenant_id = :t)"),
            {"t": tenant_id},
        )
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": tenant_id})
        conn.execute(text("DELETE FROM agents WHERE tenant_id = :t"), {"t": tenant_id})


def test_page_events_is_bounded_ordered_filtered_and_tenant_scoped(engine, tenant):
    runs, events = RunStore(engine), EventLog(engine)
    run_id = uuid4()
    runs.create_run(tenant, uuid4(), 1, "hi", run_id)
    events.append(tenant, run_id, "start", "run_started", {})
    for n in range(3):
        events.append(tenant, run_id, f"step:s{n}:started", "step_started", {"step_id": f"s{n}"})
    events.append(tenant, run_id, "step:s2:failed", "step_failed", {"step_id": "s2"})

    first = events.page_events(tenant, run_id, limit=2)
    assert [key for key, _ in first] == ["start", "step:s0:started"]
    rest = events.page_events(tenant, run_id, after_seq=first[-1][1].seq, limit=10)
    assert [key for key, _ in rest] == ["step:s1:started", "step:s2:started", "step:s2:failed"]
    failed = events.page_events(tenant, run_id, limit=10, types=("step_failed",))
    assert [(key, event.data["step_id"]) for key, event in failed] == [("step:s2:failed", "s2")]
    assert events.page_events("another-tenant", run_id, limit=10) == []


def test_target_names_answers_only_the_tenants_own(engine, tenant):
    agent_id = str(uuid4())
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO agents (id, tenant_id, name, draft_spec, archived, created_at, updated_at)"
                 " VALUES (:i, :t, 'Helper', '{}', false, now(), now())"),
            {"i": agent_id, "t": tenant},
        )
    store = RunStore(engine)
    assert store.target_names(tenant, [agent_id], []) == {agent_id: "Helper"}
    assert store.target_names("another-tenant", [agent_id], []) == {}
    assert store.target_names(tenant, [], []) == {}
