"""A tool run may be created with its start-time grant set (`runs.grant_set`); without one the column stays NULL."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import text

SET = {"enforced": True, "mcp_servers": [], "secrets": ["crm_token"], "unavailable": False}


@pytest.fixture
def cleanup(engine, test_tenant):
    yield
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": test_tenant})


def test_a_tool_run_keeps_the_grant_set_it_was_created_with(run_store, test_tenant, cleanup):
    run_id = uuid4()
    run_store.create_tool_run(test_tenant, "http.request", "{}", run_id, grant_set=SET)
    assert run_store.get_grant_set(test_tenant, run_id) == SET
    # Written once: neither a retry of the create nor a later claim changes it.
    run_store.create_tool_run(test_tenant, "http.request", "{}", run_id, grant_set={**SET, "secrets": ["other"]})
    assert run_store.claim_grant_set(test_tenant, run_id, {**SET, "secrets": []}) == SET


def test_a_tool_run_created_without_one_has_none(run_store, test_tenant, cleanup):
    run_id = uuid4()
    run_store.create_tool_run(test_tenant, "clock.now", "{}", run_id)
    assert run_store.get_grant_set(test_tenant, run_id) is None
    assert run_store.claim_grant_set(test_tenant, run_id, SET) == SET  # the column is SQL NULL, not JSON null
