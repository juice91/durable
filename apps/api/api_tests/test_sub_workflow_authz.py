"""Who may publish a workflow that runs another one (docs/iam.md, "Sub-workflows"): the publisher needs `run` on
every child (a role that gives it, or a runner grant on that child), and what the children use is granted to the
parent on the publish card. The real `OpenFgaPolicy` over `ModelServer`, and the real publish approval service."""

from __future__ import annotations

import uuid

import pytest
from eap_secrets import KEY_ENV, generate_key

from .iam_model_engine import AllowAll
from .run_helpers import requires_pg
from .test_agent_grants_api import _audit, _secret, _workflow
from .test_agent_grants_api import world as _grants_world  # noqa: F401
from .test_iam_p2b_wave1 import API, WF_SPEC, World
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401

pytestmark = requires_pg


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(KEY_ENV, generate_key())


@pytest.fixture
def world(_grants_world):  # noqa: F811
    return _grants_world


def calls(child: str, name: str = "Parent") -> dict:
    return {"name": name, "input_schema": {"type": "object"}, "start": "call",
            "steps": [{"id": "call", "type": "workflow", "workflow_id": child, "input": {}}]}


def make(w: World, spec: dict, user: str) -> str:
    made = w.client.post(f"{API}/workflows", json={"spec": spec}, headers=w.h(user))
    assert made.status_code == 201, made.text
    return made.json()["id"]


def publish(w: World, workflow_id: str, user: str):
    return w.client.post(f"{API}/workflows/{workflow_id}/versions", headers=w.h(user))


def narrowed(w: World, user: str) -> None:
    """`user` loses every role and keeps only what is granted on single resources."""
    w.engine.roles = {**w.engine.roles, user: frozenset()}


def test_publishing_needs_run_on_the_child_which_a_runner_grant_gives(world: World):
    world.use(world.engine)
    child = make(world, WF_SPEC, "ann")
    assert publish(world, child, "ann").status_code == 201
    parent = make(world, calls(child), "ann")
    narrowed(world, "vic")
    world.grant("vic", "editor", "workflow", parent)  # may edit and publish the parent, nothing on the child

    refused = publish(world, parent, "vic")
    assert refused.status_code == 404, refused.text  # an unreadable child answers as a missing one
    assert world.client.get(f"{API}/workflows/{parent}/versions", headers=world.h("ann")).json() == []

    world.grant("vic", "viewer", "workflow", child)  # readable, still not runnable
    assert publish(world, parent, "vic").status_code == 403

    world.grant("vic", "runner", "workflow", child)
    assert publish(world, parent, "vic").status_code == 201


def test_a_restore_needs_run_on_the_child_too(world: World):
    world.use(world.engine)
    child = make(world, WF_SPEC, "ann")
    assert publish(world, child, "ann").status_code == 201
    parent = make(world, calls(child), "ann")
    assert publish(world, parent, "ann").status_code == 201
    patched = world.client.patch(f"{API}/workflows/{parent}", json={"spec": WF_SPEC}, headers=world.h("ann"))
    assert patched.status_code == 200, patched.text
    assert publish(world, parent, "ann").status_code == 201
    narrowed(world, "vic")
    world.grant("vic", "editor", "workflow", parent)
    restore = world.client.post(f"{API}/workflows/{parent}/versions/1/restore", json={}, headers=world.h("vic"))
    assert restore.status_code == 404, restore.text


def test_the_childs_secrets_are_granted_to_the_parent_by_the_publish(world: World):
    world.use(world.engine)
    _secret(world)
    child = _workflow(world, user="ann")  # an http.request step naming secret:crm_token
    assert publish(world, child, "ann").status_code == 201
    middle = make(world, calls(child, "Middle"), "ann")
    assert publish(world, middle, "ann").status_code == 201
    parent = make(world, calls(middle), "ann")
    url = f"{API}/workflows/{parent}"

    card = world.client.get(f"{url}/publish-grants", headers=world.h("eve")).json()
    assert card["newly_uses"]["secrets"] == ["crm_token"] and card["can_approve"] is False
    assert publish(world, parent, "eve").status_code == 403
    assert publish(world, parent, "ann").status_code == 201
    access = world.client.get(f"{url}/access", headers=world.h("ann")).json()
    assert [(g["name"], g["used_by_latest"]) for g in access["grants"]] == [("crm_token", True)]
    granted = [r for r in _audit(world, "grant_agent_use") if r["resource_id"] == parent]
    assert [r["detail"]["name"] for r in granted] == ["secret:crm_token"]


def test_an_engine_without_grants_still_publishes(world: World):
    world.use(AllowAll())
    child = make(world, WF_SPEC, "ann")
    assert publish(world, child, "eve").status_code == 201
    assert publish(world, make(world, calls(child), "eve"), "eve").status_code == 201


def test_approving_a_publish_card_needs_run_on_the_child(world: World, monkeypatch):
    from types import SimpleNamespace

    from eap_iam import Principal
    from sqlalchemy.orm import Session

    from eap_api.services import approvals as module
    from eap_api.services.access import Access
    from eap_api.services.authz import AuthzService
    from eap_api.services.errors import Forbidden, NotFound

    world.use(world.engine)
    child = make(world, WF_SPEC, "ann")
    assert publish(world, child, "ann").status_code == 201
    parent = make(world, calls(child), "ann")
    narrowed(world, "vic")
    world.grant("vic", "approver", "workflow", parent)
    world.grant("vic", "editor", "workflow", parent)  # approving a publish needs `publish` on what is published
    row = {"run_id": uuid.uuid4(), "kind": "tool", "approval_key": "c1", "root_run_id": uuid.uuid4(), "agent_id": None,
           "workflow_id": parent, "tool_name": "architect__publish_workflow", "args": {"id": parent}, "status": "pending"}
    woken: list[str] = []
    monkeypatch.setattr(module, "decide_approval", lambda *a, **k: woken.append(k["decision"]) or SimpleNamespace(
        outcome="created", notified=True, waiting=True, operation=None, recorded_decision=lambda: None))
    store = SimpleNamespace(get=lambda *a: row, run_target=lambda *a: (None, parent))
    principal = Principal(tenant_id=world.tenant, kind="user", subject="vic", provider="t", roles=frozenset())
    with Session(world.app.state.database_engine) as session:
        service = module.ApprovalService(store, SimpleNamespace(), SimpleNamespace(),
                                         Access(AuthzService(world.engine), principal), session)
        with pytest.raises((Forbidden, NotFound)):
            service.decide_tool(world.tenant, "vic", row["run_id"], "c1", "approved", None)
        assert woken == []
        service.decide_tool(world.tenant, "vic", row["run_id"], "c1", "denied", None)  # a refusal needs nothing on it
        world.grant("vic", "runner", "workflow", child)
        service.decide_tool(world.tenant, "vic", row["run_id"], "c1", "approved", None)
    assert woken == ["denied", "approved"]
