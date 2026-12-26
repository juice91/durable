"""Who may publish a workflow with a `kb.originals.move` step: `edit` on the named knowledge base and tenant admin,
through every way to publish; and where the tool is refused outright (an agent definition, a tool test run). The real
`OpenFgaPolicy` over `ModelServer` (admin ann, editor eve), against the real API on Postgres."""

from __future__ import annotations

import uuid

import pytest
from eap_db.testing import delete_tenant_rows

from .run_helpers import requires_pg
from .test_iam_p2b_wave1 import API, World
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401
from .test_workflow_runs_api import AGENT_SPEC

pytestmark = requires_pg

TOOL = "kb.originals.move"
REFUSED = "kb_originals_not_allowed"


@pytest.fixture
def world(_wave1_world):  # noqa: F811
    _wave1_world.use(_wave1_world.engine)
    yield _wave1_world
    with _wave1_world.app.state.database_engine.begin() as conn:
        delete_tenant_rows(conn, _wave1_world.tenant, "knowledge_bases")


def _kb(w: World, name: str = "Catalogue") -> str:
    r = w.client.post(f"{API}/knowledge-bases", json={"name": name, "embedding_model": "test:hash"}, headers=w.h("ann"))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def moves(kb_id, name: str = "Move") -> dict:
    return {"name": name, "input_schema": {"type": "object"}, "start": "move",
            "steps": [{"id": "move", "type": "tool", "tool_id": TOOL, "input": {"knowledge_base_id": kb_id}}]}


def plain(name: str = "Move") -> dict:
    return {"name": name, "input_schema": {"type": "object"}, "start": "now",
            "steps": [{"id": "now", "type": "tool", "tool_id": "clock.now", "input": {}}]}


def _draft(w: World, spec: dict, user: str = "eve") -> str:
    made = w.client.post(f"{API}/workflows", json={"spec": spec}, headers=w.h(user))
    assert made.status_code == 201, made.text
    return made.json()["id"]


def _publish(w: World, workflow_id: str, user: str):
    return w.client.post(f"{API}/workflows/{workflow_id}/versions", headers=w.h(user))


def _versions(w: World, workflow_id: str) -> list:
    return w.client.get(f"{API}/workflows/{workflow_id}/versions", headers=w.h("ann")).json()


def test_publishing_needs_tenant_admin_and_names_the_knowledge_base(world: World):
    workflow_id = _draft(world, moves(_kb(world)))
    refused = _publish(world, workflow_id, "eve")  # an editor: edit on the knowledge base, not admin
    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == REFUSED
    assert "`Catalogue`" in refused.json()["detail"] and "tenant admin" in refused.json()["detail"]
    assert _versions(world, workflow_id) == []
    assert _publish(world, workflow_id, "ann").status_code == 201


def test_a_restore_is_a_publish(world: World):
    workflow_id = _draft(world, moves(_kb(world)))
    assert _publish(world, workflow_id, "ann").status_code == 201
    assert world.client.patch(f"{API}/workflows/{workflow_id}", json={"spec": plain()}, headers=world.h("eve")).status_code == 200
    assert _publish(world, workflow_id, "eve").status_code == 201  # without the step, an editor publishes
    url = f"{API}/workflows/{workflow_id}/versions/1/restore"
    refused = world.client.post(url, json={}, headers=world.h("eve"))
    assert refused.status_code == 403 and refused.json()["code"] == REFUSED, refused.text
    assert world.client.post(url, json={}, headers=world.h("ann")).status_code == 201


def test_the_architects_page_cannot_publish_it_for_an_editor(world: World):
    kb_id = _kb(world)
    spec = {"id": "move-originals", "name": "Move originals", 
            "steps": [{"id": "move", "kind": "tool", "tool": TOOL, "params": {"knowledge_base_id": kb_id}}]}
    body = {"spec": spec, "publish": True}
    refused = world.client.post(f"{API}/architect/workflows", json=body, headers=world.h("eve"))
    assert refused.status_code == 403 and refused.json()["code"] == REFUSED, refused.text
    done = world.client.post(f"{API}/architect/workflows", json=body, headers=world.h("ann"))
    assert done.status_code == 200, done.text and done.json()["published"]


def test_the_publish_card_names_the_knowledge_base_and_who_may_approve(world: World):
    workflow_id = _draft(world, moves(_kb(world)))
    url = f"{API}/workflows/{workflow_id}/publish-grants"
    card = world.client.get(url, headers=world.h("eve")).json()
    assert card["can_approve"] is False and "knowledge base `Catalogue`" in card["message"]
    assert world.client.get(url, headers=world.h("ann")).json()["can_approve"] is True


@pytest.mark.parametrize("kb_id,reason", [
    ({"$ref": "input.kb"}, "must be a literal"),
    ("00000000-0000-4000-8000-0000000000aa", "does not exist"),
], ids=["a_reference", "an_unknown_id"])
def test_the_step_names_an_existing_knowledge_base_literally(world: World, kb_id, reason):
    refused = _publish(world, _draft(world, moves(kb_id)), "ann")
    assert refused.status_code == 422 and reason in refused.json()["detail"], refused.text


def test_an_agent_definition_naming_the_tool_is_refused(world: World):
    made = world.client.post(f"{API}/agents", json={"spec": {**AGENT_SPEC, "tools": [TOOL]}}, headers=world.h("ann"))
    if made.status_code == 201:  # a draft may hold it; it is never published
        made = world.client.post(f"{API}/agents/{made.json()['id']}/versions", headers=world.h("ann"))
    assert made.status_code == 422 and "workflow tool step" in made.json()["detail"], made.text


def test_the_tool_catalogue_marks_it_as_a_workflow_step_only(world: World):
    listed = {t["id"]: t for t in world.client.get(f"{API}/tools", headers=world.h("ann")).json()}
    assert listed[TOOL]["workflow_step_only"] is True and "workflow_step_only" not in listed["clock.now"]


def test_a_tool_test_run_of_it_is_refused(world: World):
    r = world.client.post(
        f"{API}/tools/{TOOL}/runs", json={"input": {"knowledge_base_id": _kb(world)}}, headers=world.h("ann"))
    assert r.status_code == 422 and "workflow tool step" in r.text, r.text
    assert world.count("runs") == 0


def _card(w: World, user: str, workflow_id: str, monkeypatch):
    """An ApprovalService for `user` whose stored approval is the Architect's publish of the workflow, and what each
    recorded decision was handed."""
    from types import SimpleNamespace

    from eap_iam import Principal
    from sqlalchemy.orm import Session

    from eap_api.services import approvals as module
    from eap_api.services.access import Access
    from eap_api.services.authz import AuthzService

    row = {
        "run_id": uuid.uuid4(), "kind": "tool", "approval_key": "call_1", "root_run_id": uuid.uuid4(), "agent_id": None,
        "workflow_id": workflow_id, "tool_name": "architect__publish_workflow", "args": {"id": workflow_id},
        "prompt": None, "status": "pending", "requested_at": None, "deadline": None, "decided_at": None,
        "decision": None, "decided_by": None, "run_status": "waiting",
    }
    store = SimpleNamespace(get=lambda *a: row, run_target=lambda *a: (None, workflow_id))
    events = SimpleNamespace(get_event=lambda *a: None)
    decided: list[dict] = []

    def fake_decide(*a, **k):
        decided.append(k)
        return SimpleNamespace(outcome="recorded", notified=True, waiting=True, operation=None, recorded_decision=lambda: None)

    monkeypatch.setattr(module, "decide_approval", fake_decide)
    principal = Principal(tenant_id=w.tenant, kind="user", subject=user, provider="t",
                          roles=frozenset({"admin"} if user == "ann" else {"editor"}))
    session = Session(w.app.state.database_engine)
    service = module.ApprovalService(store, events, SimpleNamespace(), Access(AuthzService(w.engine), principal), session)
    return service, decided, session


def test_the_approval_of_the_architects_publish_is_checked_and_records_what_was_checked(world: World, monkeypatch):
    from eap_api.services.errors import Forbidden

    kb_id = _kb(world)
    workflow_id = _draft(world, moves(kb_id), "ann")
    world.grant("eve", "approver", "workflow", workflow_id)

    service, decided, session = _card(world, "eve", workflow_id, monkeypatch)
    grants = service.get(world.tenant, uuid.uuid4(), "tool", "call_1")["grants"]
    assert grants["can_approve"] is False and "knowledge base `Catalogue`" in grants["message"]
    with pytest.raises(Forbidden) as refused:
        service.decide_tool(world.tenant, "eve", uuid.uuid4(), "call_1", "approved", None)
    assert refused.value.code == REFUSED and "`Catalogue`" in refused.value.message
    assert decided == []
    session.close()

    service, decided, session = _card(world, "ann", workflow_id, monkeypatch)
    service.decide_tool(world.tenant, "ann", uuid.uuid4(), "call_1", "approved", None)
    assert decided[0]["checked_facts"] == {"kb_originals": [kb_id]}
    session.close()
