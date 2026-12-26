"""Publishing from the Architect page (`POST /architect/agents` and `/architect/workflows` with `publish`) is the
normal publish: grants planned and written, an admin's approval where the plan needs one (docs/iam.md, "Publish is the
grant"). The real `OpenFgaPolicy` over `ModelServer` (admin ann, editor eve), as in test_agent_grants_api."""

from __future__ import annotations

import uuid

import pytest
from eap_api.services.architect import ArchitectService

from .test_agent_grants_api import API, World, _audit, _connection, _env, _secret, _server  # noqa: F401
from .test_agent_grants_api import world  # noqa: F401
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401

WORKFLOW_STEP = {
    "kind": "tool", "id": "post", "tool": "http.request",
    "params": {"method": "POST", "url": "https://example.com/hook", "headers": {"Authorization": "secret:crm_token"}},
}


def _architect_agent(name: str, **extra) -> dict:
    return {"name": name, "id": name.lower(), "instructions": "Help.", "model": "test:echo", **extra}


def _grants(w: World, kind: str, resource_id: str) -> list[tuple[str, str]]:
    r = w.client.get(f"{API}/{kind}s/{resource_id}/access", headers=w.h("ann"))
    return sorted((g["kind"], g["name"]) for g in r.json()["grants"])


def _save_agent(w: World, user: str, spec: dict, publish: bool = True):
    return w.client.post(f"{API}/architect/agents", json={"spec": spec, "publish": publish}, headers=w.h(user))


def _save_workflow(w: World, user: str, name: str, publish: bool = True, **body):
    spec = {"name": name, "id": name.lower(), "steps": [WORKFLOW_STEP]}
    return w.client.post(f"{API}/architect/workflows", json={"spec": spec, "publish": publish, **body}, headers=w.h(user))


def test_an_agent_published_from_the_architect_page_gets_the_grants_of_the_normal_publish(world: World, monkeypatch):
    async def listing(self, tenant_id, servers):  # what the server lists: no network in a test
        return {name: ("list",) for name in servers}

    monkeypatch.setattr(ArchitectService, "_mcp_tools", listing)
    world.use(world.engine)
    _secret(world)
    _connection(world)
    _server(world)
    extra = {"secrets": ["crm_token"], "connections": ["crm"]}

    normal = world.client.post(f"{API}/agents", json={"spec": {
        "name": "Normal", "instructions": "Help.", "model": {"provider": "test", "name": "echo"}, **extra,
        "mcp_tools": [{"server": "tickets", "tool": "list"}]}}, headers=world.h("ann")).json()["id"]
    assert world.client.post(f"{API}/agents/{normal}/versions", headers=world.h("ann")).status_code == 201

    done = _save_agent(world, "ann", _architect_agent("Paged", mcp_tools=[{"server": "tickets", "tool": "list"}], **extra))
    assert done.status_code == 200, done.text
    assert done.json()["published"] is True and done.json()["version"] == 1
    assert _grants(world, "agent", done.json()["agent_id"]) == _grants(world, "agent", normal)
    assert _grants(world, "agent", normal) == [
        ("connection", "crm"), ("mcp_server", "tickets"), ("secret", "crm_token")]
    reasons = {r["detail"]["name"]: r["detail"]["reason"] for r in _audit(world, "grant_agent_use")
               if r["resource_id"] == done.json()["agent_id"]}
    assert reasons == {
        "connection:crm": "published version 1", "mcp_server:tickets": "published version 1",
        "secret:crm_token": "published version 1"}


def test_an_agent_published_from_the_architect_page_that_needs_approval_waits_for_an_admin(world: World):
    world.use(world.engine)
    _secret(world)
    spec = _architect_agent("Needs", secrets=["crm_token"])

    refused = _save_agent(world, "eve", spec)  # an editor cannot approve a publish that newly uses a secret
    normal = world.client.post(f"{API}/agents", json={"spec": {
        "name": "Normal", "instructions": "Help.", "model": {"provider": "test", "name": "echo"}, "secrets": ["crm_token"]}},
        headers=world.h("eve")).json()["id"]
    plain = world.client.post(f"{API}/agents/{normal}/versions", headers=world.h("eve"))
    assert plain.status_code == 403
    assert refused.status_code == plain.status_code, refused.text
    assert "an admin must approve" in refused.json()["detail"]
    assert refused.json()["detail"] == plain.json()["detail"]
    agents = world.client.get(f"{API}/agents", headers=world.h("ann")).json()
    assert [a["name"] for a in agents if a["name"] == "Needs"] == []  # the draft write was rolled back with it
    assert _audit(world, "grant_agent_use") == []

    done = _save_agent(world, "ann", spec)  # the admin's save is the approval
    assert done.status_code == 200, done.text
    assert _grants(world, "agent", done.json()["agent_id"]) == [("secret", "crm_token")]


def test_a_workflow_published_from_the_architect_page_gets_the_grants_of_the_normal_publish(world: World):
    world.use(world.engine)
    _secret(world)
    normal = world.client.post(f"{API}/workflows", json={"spec": {
        "name": "NormalWf", "input_schema": {"type": "object"}, "start": "post", "steps": [{
            "id": "post", "type": "tool", "tool_id": "http.request",
            "input": {"method": "POST", "url": "https://example.com/hook", "headers": {"Authorization": "secret:crm_token"}}}]}},
        headers=world.h("ann")).json()["id"]
    assert world.client.post(f"{API}/workflows/{normal}/versions", headers=world.h("ann")).status_code == 201

    done = _save_workflow(world, "ann", "PagedWf")
    assert done.status_code == 200, done.text
    assert done.json()["published"] is True and done.json()["version"] == 1
    assert _grants(world, "workflow", done.json()["workflow_id"]) == _grants(world, "workflow", normal) == [
        ("secret", "crm_token")]


def test_a_workflow_published_from_the_architect_page_that_needs_approval_waits_for_an_admin(world: World):
    world.use(world.engine)
    _secret(world)
    refused = _save_workflow(world, "eve", "NeedsWf")
    assert refused.status_code == 403 and refused.json()["code"] == "grant_approval_required", refused.text
    assert "an admin must approve" in refused.json()["detail"]
    workflows = world.client.get(f"{API}/workflows", headers=world.h("ann")).json()
    assert [w for w in workflows if w["name"] == "NeedsWf"] == []  # nothing was saved or published
    assert _audit(world, "grant_workflow_use") == []

    done = _save_workflow(world, "ann", "NeedsWf")
    assert done.status_code == 200, done.text
    assert _grants(world, "workflow", done.json()["workflow_id"]) == [("secret", "crm_token")]


def test_publishing_the_agents_of_a_workflow_from_the_architect_page_still_grants_them(world: World):
    world.use(world.engine)
    _secret(world)
    assert _save_agent(world, "ann", _architect_agent("Helper", secrets=["crm_token"]), publish=False).status_code == 200
    spec = {"name": "Flow", "id": "flow", "steps": [{"kind": "agent", "id": "hi", "agent": "helper", "prompt": "{{input}}"}]}
    done = world.client.post(f"{API}/architect/workflows", json={"spec": spec, "publish": True, "publish_agents": True},
                             headers=world.h("ann"))
    assert done.status_code == 200, done.text
    (published,) = done.json()["published_agents"]
    assert (published["slug"], published["version"]) == ("helper", 1)
    assert _grants(world, "agent", published["agent_id"]) == [("secret", "crm_token")]

    # an editor's go-live is refused as a whole when an agent it publishes needs an admin
    assert _save_agent(world, "eve", _architect_agent("Helper2", secrets=["crm_token"]), publish=False).status_code == 200
    again = {"name": "Flow2", "id": "flow2", "steps": [{"kind": "agent", "id": "hi", "agent": "helper2", "prompt": "{{input}}"}]}
    refused = world.client.post(f"{API}/architect/workflows", json={"spec": again, "publish": True, "publish_agents": True},
                                headers=world.h("eve"))
    assert refused.status_code == 403 and "an admin must approve" in refused.json()["detail"], refused.text
    helper2 = next(a["id"] for a in world.client.get(f"{API}/agents", headers=world.h("ann")).json() if a["name"] == "Helper2")
    assert world.client.get(f"{API}/agents/{helper2}/versions", headers=world.h("ann")).json() == []
    assert [w for w in world.client.get(f"{API}/workflows", headers=world.h("ann")).json() if w["name"] == "Flow2"] == []
