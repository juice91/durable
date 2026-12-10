"""`workflow_archive_facts`: what archiving a workflow touches, read for an operation card."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from eap_db.testing import delete_tenant_rows
from eap_run_store import ScheduleStore
from eap_run_store.definitions import publish_workflow, set_workflow_archived, workflow_archive_facts

T0 = datetime(1970, 1, 1, tzinfo=timezone.utc)


def tool_spec(name: str) -> dict:
    return {"name": name, "input_schema": {"type": "object"}, "start": "now",
            "steps": [{"id": "now", "type": "tool", "tool_id": "clock.now", "input": {}}]}


def calling(name: str, child: str) -> dict:
    return {"name": name, "input_schema": {"type": "object"}, "start": "call",
            "steps": [{"id": "call", "type": "workflow", "workflow_id": child, "input": {}}]}


@pytest.fixture
def tenant(engine):
    t = f"test_tenant_{uuid4().hex[:8]}"
    yield t
    with engine.begin() as conn:
        delete_tenant_rows(conn, t, "workflow_schedules", "runs", "workflow_versions", "workflows")


def add(engine, tenant: str, spec: dict, *, publish: bool = True) -> str:
    wid = str(uuid4())
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO workflows (id, tenant_id, name, draft_spec, created_at, updated_at)"
                 " VALUES (:i, :t, :n, CAST(:d AS jsonb), now(), now())"),
            {"i": wid, "t": tenant, "n": spec["name"], "d": json.dumps(spec)})
    if publish:
        with engine.begin() as conn:
            publish_workflow(conn, tenant, wid, created_by="u")
    return wid


def test_facts_list_schedules_runs_and_callers(engine, tenant):
    target = add(engine, tenant, tool_spec("Target"))
    add(engine, tenant, calling("Caller B", target))
    add(engine, tenant, calling("Caller A", target))
    add(engine, tenant, calling("Unpublished", target), publish=False)  # no published version: not a caller
    gone = add(engine, tenant, calling("Archived caller", target))
    with engine.begin() as conn:
        set_workflow_archived(conn, tenant, gone, True)
    add(engine, tenant, tool_spec("Bystander"))
    schedules = ScheduleStore(engine)
    live = schedules.create(tenant, target, name="live", cron="* * * * *", timezone="UTC", input={}, next_fire_at=T0)
    off = schedules.create(tenant, target, name="off", cron="* * * * *", timezone="UTC", input={}, next_fire_at=T0)
    schedules.update(tenant, off["id"], active=False)
    with engine.begin() as conn:
        for status in ("queued", "running", "succeeded"):
            conn.execute(text(
                "INSERT INTO runs (id, tenant_id, kind, workflow_id, workflow_version, status, input, created_at, updated_at)"
                " VALUES (:id, :t, 'workflow', :w, 1, :s, '{}', now(), now())"),
                {"id": str(uuid4()), "t": tenant, "w": target, "s": status})
    with engine.begin() as conn:
        facts = workflow_archive_facts(conn, tenant, target)
    assert facts is not None and facts.name == "Target" and facts.archived is False
    assert facts.schedules == ((live["id"], "live"),)
    assert facts.active_runs == 2
    assert facts.callers == ("Caller A", "Caller B")


def test_unknown_and_other_tenants_workflow_are_none(engine, tenant):
    wid = add(engine, tenant, tool_spec("Mine"))
    with engine.begin() as conn:
        assert workflow_archive_facts(conn, tenant, str(uuid4())) is None
        assert workflow_archive_facts(conn, "someone_else", wid) is None
