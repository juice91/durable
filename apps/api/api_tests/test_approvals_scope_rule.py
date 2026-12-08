"""Who may decide an approval (docs/iam.md, "Approvals"): a person; a key only with `approvals:own` or `architect` and only
for a run that key started itself; a key with `mcp` alone not at all. This pins the rule one place: the approvals service,
reached through the MCP control tool `approvals.decide` (the REST routes refuse keys at authentication)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx2 as httpx
import pytest

from eap_run_store import ApiKeyStore, EventLog, RunStore

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import cleanup_tenant, requires_pg

pytestmark = requires_pg

CALL = "call_1"


@pytest.fixture
def setup(world):  # noqa: F811
    tenant, headers = world.tenant_of()
    keys = ApiKeyStore(world.app.state.database_engine)

    ids: dict[str, str] = {}

    def key(*scopes: str) -> str:
        made = keys.create(tenant, name="k", created_by="test", scopes=list(scopes))
        ids[made.key] = made.record.id
        return made.key

    agent_id = world.publish_agent(headers)
    architect_id = world.publish_agent(headers)
    world.sql("UPDATE agents SET builtin = true, slug = 'architect' WHERE id = :i", i=architect_id)
    yield SimpleNamespace(tenant=tenant, headers=headers, key=key, ids=ids, agent_id=agent_id, architect_id=architect_id)
    world.sql("DELETE FROM pending_approvals WHERE tenant_id = :t", t=tenant)
    cleanup_tenant(world.app.state.database_engine, tenant)


def waiting_run_of(world, setup, key: str | None, agent_id: str) -> str:  # noqa: F811
    """A run started by `key` (through agent.chat), or by nobody when `key` is None, that waits for a tool approval."""
    if key is None:
        run_id = str(uuid.uuid4())
        RunStore(world.app.state.database_engine).create_run(setup.tenant, agent_id, 1, "hi", uuid.UUID(run_id))
    else:
        started = world.call(key, "agent.chat", {"agent_id": agent_id, "message": "hi", "wait_seconds": 0})
        assert not started.is_error, started.data
        run_id = started.data["run_id"]
    EventLog(world.app.state.database_engine).append_approval_waiting(setup.tenant, uuid.UUID(run_id), "tool", CALL, {
        "tool_call_id": CALL, "tool_name": "tickets.create", "args": {}, "workflow_id": run_id,
        "deadline": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    })
    return run_id


def decide(world, key: str, run_id: str):  # noqa: F811
    return world.call(key, "approvals.decide", {"run_id": run_id, "kind": "tool", "key": CALL, "decision": "approve"})


def decided_by(world, run_id: str) -> list[str]:  # noqa: F811
    return [r[0] for r in world.sql("SELECT decided_by FROM pending_approvals WHERE run_id = :r AND decided_at IS NOT NULL", r=run_id)]


def test_a_person_approves_any_run(world, setup):  # noqa: F811
    run_id = waiting_run_of(world, setup, setup.key("mcp", "manage"), setup.agent_id)
    with world.rest() as http:
        done = http.post(f"/runs/{run_id}/tool-approvals/{CALL}/approve", json={}, headers=setup.headers)
    assert done.status_code == 200, done.text
    assert decided_by(world, run_id) == ["alice"]


def test_a_key_with_approvals_own_decides_the_run_it_started_and_the_decision_names_the_key(world, setup):  # noqa: F811
    key = setup.key("mcp", "manage", "approvals:own")
    run_id = waiting_run_of(world, setup, key, setup.agent_id)
    done = decide(world, key, run_id)
    assert not done.is_error, done.data
    (who,) = decided_by(world, run_id)
    assert setup.ids[key] in who


def test_a_key_with_approvals_own_cannot_decide_a_foreign_run(world, setup):  # noqa: F811
    mine = setup.key("mcp", "manage", "approvals:own")
    for starter in (setup.key("mcp", "manage", "approvals:own"), None):  # another key's run, and a run no key started
        run_id = waiting_run_of(world, setup, starter, setup.agent_id)
        refused = decide(world, mine, run_id)
        assert refused.is_error and refused.error["code"] == "approval_needs_person", refused.data
        assert decided_by(world, run_id) == []


def test_an_architect_key_decides_the_card_of_its_own_run_after_the_person_confirmed(world, setup):  # noqa: F811
    key = setup.key("mcp", "architect")
    run_id = waiting_run_of(world, setup, key, setup.architect_id)
    done = decide(world, key, run_id)
    assert not done.is_error, done.data
    assert len(decided_by(world, run_id)) == 1


def test_an_architect_key_cannot_decide_a_foreign_card(world, setup):  # noqa: F811
    mine = setup.key("mcp", "architect")
    for starter in (setup.key("mcp", "architect"), setup.key("mcp", "manage"), None):
        run_id = waiting_run_of(world, setup, starter, setup.architect_id)
        refused = decide(world, mine, run_id)
        assert refused.is_error and refused.error["code"] == "approval_needs_person", refused.data
        assert decided_by(world, run_id) == []


def test_a_manage_key_without_the_approval_scope_cannot_decide_even_its_own_run(world, setup):  # noqa: F811
    key = setup.key("mcp", "manage")
    run_id = waiting_run_of(world, setup, key, setup.agent_id)
    refused = decide(world, key, run_id)
    assert refused.is_error and refused.error["code"] == "approval_needs_person", refused.data


def test_a_key_with_mcp_alone_is_refused_at_the_tool(world, setup):  # noqa: F811
    run_id = waiting_run_of(world, setup, setup.key("mcp", "manage"), setup.agent_id)
    refused = decide(world, setup.key("mcp"), run_id)
    assert refused.is_error and refused.error["code"] == "scope_required", refused.data
