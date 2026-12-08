"""API keys over the MCP control endpoint are decided by the policy path (docs/iam.md, "API keys in the policy path"):
the real `OpenFgaPolicy` over `ModelServer` (admin ann, editor eve), the real API on Postgres."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest
from eap_run_store import ApiKeyStore

from eap_api.deps import iam_of

from .iam_model_engine import ModelServer
from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg

pytestmark = requires_pg

ROLES = {"ann": {"admin"}, "eve": {"editor"}}
SPEC = {"name": "Drafted", "instructions": "Help.", "model": {"provider": "test", "name": "echo"}}
CONNECTION = {"name": "ti", "config": {"provider": "ti"}, "credential_refs": {}}


class Members:
    configured = True

    async def roles_of(self, tenant_id: str, subject: str) -> frozenset[str]:
        return frozenset(ROLES.get(subject, ()))


@pytest.fixture
def keys(world):  # noqa: F811
    engine = ModelServer().policy()
    engine.roles = {k: frozenset(v) for k, v in ROLES.items()}
    world.app.state.iam = dataclasses.replace(iam_of(world.app), policy=engine)
    for provider in world.app.state.iam.chain.providers:
        if provider.name == "apikey":
            provider._membership = Members()
    tenant, _ = world.tenant_of()

    def make(*scopes: str, owner: str | None = None) -> str:
        return ApiKeyStore(world.app.state.database_engine).create(
            tenant, name="k", scopes=list(scopes), created_by=owner or "ann", owner_subject=owner,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        ).key

    return make


def _refused(reply) -> bool:
    return reply.is_error and reply.error["code"] in ("forbidden", "not_found")


def test_a_tenant_manage_key_authors_but_neither_publishes_nor_administers(world, keys):  # noqa: F811
    key = keys("agui:run", "manage")
    saved = world.call(key, "agent.save_draft", {"spec": SPEC})
    assert not saved.is_error, saved.data
    agent_id = saved.data["id"]
    for tool, args in (
        ("agent.publish", {"agent_id": agent_id}),
        ("agent.archive", {"agent_id": agent_id}),
        ("settings.connection.create", CONNECTION),
    ):
        reply = world.call(key, tool, args)
        assert _refused(reply), (tool, reply.data)
    publisher = keys("agui:run", "manage", "publish")
    published = world.call(publisher, "agent.publish", {"agent_id": agent_id})
    assert not published.is_error, published.data


def test_an_editors_personal_key_has_no_admin_only_action(world, keys):  # noqa: F811
    editor = keys("manage", owner="eve")
    saved = world.call(editor, "agent.save_draft", {"spec": SPEC})
    assert not saved.is_error, saved.data
    published = world.call(editor, "agent.publish", {"agent_id": saved.data["id"]})
    assert not published.is_error, published.data  # an editor publishes, so does the editor's key
    refused = world.call(editor, "settings.connection.create", CONNECTION)
    assert _refused(refused), refused.data
    allowed = world.call(keys("manage", owner="ann"), "settings.connection.create", CONNECTION)
    assert not _refused(allowed), allowed.data  # the same call by an admin's key reaches the service


def test_a_key_without_the_approval_scope_decides_nothing_over_mcp(world, keys):  # noqa: F811
    from uuid import uuid4

    from eap_run_store import RunActor

    key = keys("agui:run", "manage")
    agent_id = world.call(key, "agent.save_draft", {"spec": SPEC}).data["id"]
    runs, events = world.app.state.run_stores
    tenant = world.tenants[-1]
    run_id = uuid4()
    runs.create_run(tenant, agent_id, 1, "hi", run_id, actor=RunActor(kind="user", subject="ann"))
    events.append(tenant, run_id, "start", "run_started", {})
    events.append_approval_waiting(tenant, run_id, "tool", "c1", {
        "tool_call_id": "c1", "tool_name": "x", "args": {},
        "deadline": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    })
    args = {"run_id": str(run_id), "kind": "tool", "key": "c1", "decision": "approve"}
    for caller in (key, keys("manage", owner="ann"), keys("manage", "approvals:own", owner="ann")):
        reply = world.call(caller, "approvals.decide", args)
        assert reply.is_error and reply.error["code"] == "approval_needs_person", reply.data


def test_a_connected_chat_products_key_reads_through_the_policy_and_authors_nothing(world, keys):  # noqa: F811
    agent_id = world.call(keys("manage"), "agent.save_draft", {"spec": SPEC}).data["id"]
    chat = keys("mcp", "architect")
    for tool, args in (
        ("agent.get", {"agent_id": agent_id}),
        ("kb.list", {}),
        ("memory.store.list", {}),
        ("settings.connection.list", {}),
        ("mcp.server.list", {}),
    ):
        reply = world.call(chat, tool, args)
        assert not reply.is_error, (tool, reply.data)
    refused = world.call(chat, "agent.save_draft", {"spec": SPEC})  # the policy allows `create`; the tool list does not
    assert refused.is_error and refused.error["code"] == "scope_required", refused.data
