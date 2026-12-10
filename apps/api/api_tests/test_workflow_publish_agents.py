"""Publishing a workflow together with the draft agents it runs (`publish_agents: true`): one transaction, each
agent through the normal agent publish (authz, validation, grants, audit); without the opt-in the refusal lists them."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from eap_secrets import KEY_ENV, generate_key
from sqlalchemy import text

from .conftest import get_auth_header
from .iam_model_engine import AllowAll
from .run_helpers import requires_pg
from .test_agent_grants_api import _agent, _audit, _secret, _server
from .test_agent_grants_api import world as _grants_world  # noqa: F401
from .test_iam_p2b_wave1 import API, World
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401

pytestmark = requires_pg


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(KEY_ENV, generate_key())


@pytest.fixture
def world(_grants_world):  # noqa: F811
    _grants_world.use(AllowAll())
    return _grants_world


def _draft_agent(w: World, name: str, user: str = "ann", **extra: Any) -> str:
    spec = {"name": name, "instructions": f"I am {name}.", "model": {"provider": "test", "name": "echo"}, **extra}
    made = w.client.post(f"{API}/agents", json={"spec": spec}, headers=w.h(user))
    assert made.status_code == 201, made.text
    return made.json()["id"]


def _step(step_id: str, agent_id: str, nxt: str | None = None, version: int | None = None) -> dict[str, Any]:
    return {"id": step_id, "type": "agent", "agent_id": agent_id, "version": version,
            "input": {"prompt": {"$ref": "input.q"}}, "next": nxt}


def _spec(*steps: dict[str, Any], name: str = "Digest") -> dict[str, Any]:
    return {"name": f"{name}{uuid.uuid4().hex[:6]}",
            "input_schema": {"type": "object", "properties": {"q": {"type": "string"}, "items": {"type": "array"}},
                             "required": ["q", "items"]},
            "start": steps[0]["id"], "steps": list(steps)}


def _workflow(w: World, spec: dict[str, Any], user: str = "ann") -> str:
    made = w.client.post(f"{API}/workflows", json={"spec": spec}, headers=w.h(user))
    assert made.status_code == 201, made.text
    return made.json()["id"]


def _publish(w: World, workflow_id: str, user: str = "ann", body: dict[str, Any] | None = None):
    kwargs = {} if body is None else {"json": body}
    return w.client.post(f"{API}/workflows/{workflow_id}/versions", headers=w.h(user), **kwargs)


def _with_agents(w: World, workflow_id: str, user: str = "ann"):
    return _publish(w, workflow_id, user, {"publish_agents": True})


def _versions(w: World, kind: str, resource_id: str) -> list[dict[str, Any]]:
    got = w.client.get(f"{API}/{kind}/{resource_id}/versions", headers=w.h("ann"))
    assert got.status_code == 200, got.text
    return got.json()


def _nothing_published(w: World, workflow_id: str, *agent_ids: str) -> None:
    assert _versions(w, "workflows", workflow_id) == []
    for agent_id in agent_ids:
        assert _versions(w, "agents", agent_id) == []


def _slug(w: World, agent_id: str, slug: str) -> None:
    with w.app.state.database_engine.begin() as conn:
        conn.execute(text("UPDATE agents SET slug = :s WHERE id = :id"), {"s": slug, "id": agent_id})


@pytest.mark.parametrize("body", [None, {}, {"publish_agents": False}])
def test_without_the_opt_in_the_refusal_lists_the_unpublished_agents(world: World, body):
    writer = _draft_agent(world, "Writer")
    _slug(world, writer, "writer")
    workflow = _workflow(world, _spec(_step("summary", writer)))

    refused = _publish(world, workflow, body=body)
    assert refused.status_code == 422, refused.text
    answer = refused.json()
    assert answer["detail"] == f"step 'summary': agent '{writer}' has no published version ('writer', Writer)"
    assert answer["code"] == "agent_not_published"
    assert answer["agents"] == [{"step": "summary", "agent_id": writer, "id": "writer", "slug": "writer", "name": "Writer"}]
    _nothing_published(world, workflow, writer)


def test_the_opt_in_publishes_the_drafts_and_the_workflow(world: World):
    writer, checker = _draft_agent(world, "Writer"), _draft_agent(world, "Checker")
    loop = {"id": "each", "type": "foreach", "items": {"$ref": "input.items"}, "max_items": 3,
            "body": {"start": "check", "steps": [_step("check", checker)]}, "next": None}
    workflow = _workflow(world, _spec(_step("summary", writer, "each"), loop))

    done = _with_agents(world, workflow)
    assert done.status_code == 201, done.text
    body = done.json()
    assert body["version"] == 1
    assert sorted((a["name"], a["agent_id"], a["version"]) for a in body["published_agents"]) == [
        ("Checker", checker, 1), ("Writer", writer, 1)]
    assert body["unpublished_agent_drafts"] == []
    for agent_id in (writer, checker):
        (version,) = _versions(world, "agents", agent_id)
        assert version["created_via"] == f"workflow:{workflow}"
    assert len(_versions(world, "workflows", workflow)) == 1
    rows = [r for r in _audit(world, "publish_version") if r["resource_kind"] == "agents"]
    assert sorted(r["resource_id"] for r in rows) == sorted([writer, checker])
    assert {r["detail"]["name"] for r in rows} == {f"workflow:{workflow}"}


def test_an_agent_that_uses_another_listed_agent_is_published_after_it(world: World):
    helper = _draft_agent(world, "Helper")
    boss = _draft_agent(world, "Boss", agent_tools=[{"agent_id": helper}])
    workflow = _workflow(world, _spec(_step("lead", boss, "assist"), _step("assist", helper)))

    done = _with_agents(world, workflow)
    assert done.status_code == 201, done.text
    assert [a["name"] for a in done.json()["published_agents"]] == ["Helper", "Boss"]


def test_one_agent_that_cannot_publish_leaves_everything_unpublished(world: World):
    outsider = _draft_agent(world, "Outsider")  # not a step: the opt-in does not publish it
    good = _draft_agent(world, "Good")
    bad = _draft_agent(world, "Bad", agent_tools=[{"agent_id": outsider}])
    workflow = _workflow(world, _spec(_step("one", good, "two"), _step("two", bad)))

    refused = _with_agents(world, workflow)
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "agent_tool_not_published"
    assert "agent 'Bad'" in refused.json()["detail"]
    assert refused.json()["agent"] == {"agent_id": bad, "slug": None, "name": "Bad"}
    _nothing_published(world, workflow, good, bad, outsider)


def test_a_workflow_that_cannot_publish_publishes_no_agent(world: World):
    writer = _draft_agent(world, "Writer")
    missing = {"id": "gone", "type": "agent", "agent_id": str(uuid.uuid4()), "input": {"prompt": "x"}, "next": None}
    workflow = _workflow(world, _spec(_step("summary", writer)))
    patched = world.client.patch(
        f"{API}/workflows/{workflow}", json={"spec": _spec(_step("summary", writer, "gone"), missing)},
        headers=world.h("ann"))
    assert patched.status_code == 200, patched.text

    refused = _with_agents(world, workflow)
    assert refused.status_code == 422, refused.text
    assert "was not found" in refused.json()["detail"]
    _nothing_published(world, workflow, writer)


def test_a_published_agent_is_left_alone_and_its_newer_draft_is_reported(world: World):
    live, new = _draft_agent(world, "Live"), _draft_agent(world, "New")
    assert world.client.post(f"{API}/agents/{live}/versions", headers=world.h("ann")).status_code == 201
    edited = world.client.patch(
        f"{API}/agents/{live}",
        json={"spec": {"name": "Live", "instructions": "changed", "model": {"provider": "test", "name": "echo"}}},
        headers=world.h("ann"))
    assert edited.status_code == 200, edited.text
    workflow = _workflow(world, _spec(_step("one", live, "two"), _step("two", new)))

    done = _with_agents(world, workflow)
    assert done.status_code == 201, done.text
    assert [a["agent_id"] for a in done.json()["published_agents"]] == [new]
    assert done.json()["unpublished_agent_drafts"] == [
        {"agent_id": live, "slug": None, "name": "Live", "published_version": 1}]
    (version,) = _versions(world, "agents", live)
    assert version["version"] == 1 and version["spec"]["instructions"] == "I am Live."


def test_the_publish_check_lists_what_the_draft_would_publish(world: World):
    live, new = _draft_agent(world, "Live"), _draft_agent(world, "New")
    assert world.client.post(f"{API}/agents/{live}/versions", headers=world.h("ann")).status_code == 201
    workflow = _workflow(world, _spec(_step("one", live, "two"), _step("two", new, "three"), _step("three", new)))

    check = world.client.get(f"{API}/workflows/{workflow}/publish-check", headers=world.h("ann"))
    assert check.status_code == 200, check.text
    assert check.json() == {
        "unpublished_agents": [{"agent_id": new, "slug": None, "name": "New"}], "unpublished_agent_drafts": []}
    assert world.client.get(
        f"{API}/workflows/{workflow}/publish-check", headers=get_auth_header("tenant-other", "ann")).status_code == 404
    _nothing_published(world, workflow, new)


def test_publishing_with_agents_needs_publish_on_each_agent(world: World):
    world.use(world.engine)
    writer = _draft_agent(world, "Writer")
    workflow = _workflow(world, _spec(_step("summary", writer)))
    world.engine.roles = {**world.engine.roles, "vic": frozenset()}
    world.grant("vic", "editor", "workflow", workflow)
    world.grant("vic", "viewer", "agent", writer)

    assert _with_agents(world, workflow, "vic").status_code == 403
    _nothing_published(world, workflow, writer)
    world.grant("vic", "editor", "agent", writer)
    assert _with_agents(world, workflow, "vic").status_code == 201


def test_an_agents_new_grants_need_an_admin_and_are_written(world: World):
    world.use(world.engine)
    _server(world)
    _secret(world)
    agent_id = _agent(world)  # uses the MCP server `tickets`, not granted yet
    workflow = _workflow(world, _spec(_step("summary", agent_id)))

    refused = _with_agents(world, workflow, "eve")
    assert refused.status_code == 403, refused.text
    assert "an admin must approve" in refused.text, refused.text
    _nothing_published(world, workflow, agent_id)

    assert _with_agents(world, workflow, "ann").status_code == 201
    access = world.client.get(f"{API}/agents/{agent_id}/access", headers=world.h("ann")).json()
    assert [g["name"] for g in access["grants"]] == ["tickets"]


def _card(w: World, user: str, workflow_id: str, monkeypatch, *, roles: set[str]):
    """The approval service over one pending `architect__publish_workflow {publish_agents: true}` card."""
    from types import SimpleNamespace

    from eap_iam import Principal
    from sqlalchemy.orm import Session

    from eap_api.services import approvals as module
    from eap_api.services.access import Access
    from eap_api.services.authz import AuthzService

    with w.app.state.database_engine.begin() as conn:
        conn.execute(text("UPDATE workflows SET slug = 'digest' WHERE id = :id"), {"id": workflow_id})
    row = {"run_id": uuid.uuid4(), "kind": "tool", "approval_key": "c1", "root_run_id": uuid.uuid4(), "agent_id": None,
           "workflow_id": workflow_id, "tool_name": "architect__publish_workflow",
           "args": {"id": "digest", "publish_agents": True}, "prompt": None, "status": "pending", "requested_at": None,
           "deadline": None, "decided_at": None, "decision": None, "decided_by": None, "run_status": "waiting"}
    woken: list[str] = []
    monkeypatch.setattr(module, "decide_approval", lambda *a, **k: woken.append(k["decision"]) or SimpleNamespace(
        outcome="created", notified=True, waiting=True, operation=None, recorded_decision=lambda: None))
    store = SimpleNamespace(get=lambda *a: row, run_target=lambda *a: (None, workflow_id))
    events = SimpleNamespace(get_event=lambda *a: None)
    principal = Principal(tenant_id=w.tenant, kind="user", subject=user, provider="t", roles=frozenset(roles))
    session = Session(w.app.state.database_engine)
    service = module.ApprovalService(store, events, SimpleNamespace(), Access(AuthzService(w.engine), principal), session)
    return service, woken, session


def test_approving_a_card_that_publishes_agents_needs_publish_on_each(world: World, monkeypatch):
    from eap_api.services.errors import Forbidden, NotFound

    world.use(world.engine)
    writer = _draft_agent(world, "Writer")
    workflow = _workflow(world, _spec(_step("summary", writer)))
    world.engine.roles = {**world.engine.roles, "vic": frozenset()}
    world.grant("vic", "approver", "workflow", workflow)
    world.grant("vic", "editor", "workflow", workflow)
    service, woken, session = _card(world, "vic", workflow, monkeypatch, roles=set())
    with session:
        with pytest.raises((Forbidden, NotFound)):
            service.decide_tool(world.tenant, "vic", uuid.uuid4(), "c1", "approved", None)
        assert woken == []
    world.grant("vic", "editor", "agent", writer)
    service, woken, session = _card(world, "vic", workflow, monkeypatch, roles=set())
    with session:
        service.decide_tool(world.tenant, "vic", uuid.uuid4(), "c1", "approved", None)
        assert woken == ["approved"]


def test_the_card_lists_what_the_published_agents_newly_use_and_an_admin_grants_it(world: World, monkeypatch):
    from eap_api.services.errors import Forbidden

    world.use(world.engine)
    _server(world)
    agent_id = _agent(world)  # uses the MCP server `tickets`
    workflow = _workflow(world, _spec(_step("summary", agent_id)))
    world.grant("eve", "approver", "workflow", workflow)
    service, woken, session = _card(world, "eve", workflow, monkeypatch, roles={"editor"})
    with session:
        item = service.get(world.tenant, uuid.uuid4(), "tool", "c1")
        assert item["grants"]["newly_uses"] == {"mcp_servers": ["tickets"], "secrets": []}
        assert item["grants"]["can_approve"] is False and "`tickets`" in item["grants"]["message"]
        with pytest.raises(Forbidden):
            service.decide_tool(world.tenant, "eve", uuid.uuid4(), "c1", "approved", None)
        assert woken == []
    service, woken, session = _card(world, "ann", workflow, monkeypatch, roles={"admin"})
    with session:
        service.decide_tool(world.tenant, "ann", uuid.uuid4(), "c1", "approved", None)
    assert woken == ["approved"]
    assert [t[0] for t in world.server.tuples if t[1] == "granted_to"] == [f"agent:{world.tenant}/{agent_id}"]
