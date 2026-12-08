"""Shared memory stores over the API (docs/memory/shared-memory.md): the resource with its ETag, the records (read and
forgotten here, written only by agents), authorisation through the real model (admin ann, editor eve, viewer vic,
zed no member), the agent grants and the publish that newly uses a store, and forget-a-resource."""

from __future__ import annotations

import uuid

import pytest
from eap_db.testing import delete_tenant_rows
from eap_run_store import RecordWriter, SharedMemoryStore

from .iam_model_engine import AllowAll, DenyAll
from .test_iam_p2b_wave1 import API, World
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401
from .test_workflow_runs_api import AGENT_SPEC

MODEL = "test:hash768"
STORES = f"{API}/memory-stores"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_EMBEDDING_MODELS", f"{MODEL}=768")


@pytest.fixture
def world(_wave1_world):  # noqa: F811
    _wave1_world.use(_wave1_world.engine)
    yield _wave1_world
    with _wave1_world.app.state.database_engine.begin() as conn:
        delete_tenant_rows(conn, _wave1_world.tenant, "memory_records", "memory_stores")


def _create(w: World, user: str = "ann", name: str = "facts"):
    return w.client.post(STORES, json={"name": name, "embedding_model": MODEL}, headers=w.h(user))


def _store(w: World, user: str = "ann", name: str = "facts") -> str:
    r = _create(w, user, name)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _write(w: World, store_id: str, content: str, **kw) -> str:
    """A record, as an agent's tool call writes one (the API has no way to write content)."""
    done = SharedMemoryStore(w.app.state.database_engine).remember(
        w.tenant, store_id, content=content, embedding=[1.0] * 768, embedding_model=MODEL,
        writer=RecordWriter("agent", "agent-1"), idempotency_key=uuid.uuid4().hex, **kw,
    )
    return done.record["id"]


def _names(w: World, user: str, query: str = "") -> list[str]:
    r = w.client.get(f"{STORES}{query}", headers=w.h(user))
    assert r.status_code == 200, r.text
    return [s["name"] for s in r.json()["items"]]


# ------------------------------------------------------------------------------------------ the resource


def test_editors_make_a_store_viewers_read_it_and_non_members_do_not_see_it(world: World):
    assert _create(world, "vic").status_code == 403
    assert _create(world, "zed").status_code in (403, 404)
    made = _create(world, "eve")
    assert made.status_code == 201, made.text
    body = made.json()
    assert made.headers["etag"] == '"1"'
    assert (body["name"], body["embedding_model"], body["dimensions"], body["archived"], body["revision"], body["created_by"]) == (
        "facts", MODEL, 768, False, 1, "eve")
    got = world.client.get(f"{STORES}/{body['id']}", headers=world.h("vic"))
    assert got.status_code == 200 and got.json() == body and got.headers["etag"] == '"1"'
    assert world.client.get(f"{STORES}/{body['id']}", headers=world.h("zed")).status_code == 404
    assert world.client.get(f"{STORES}/{uuid.uuid4()}", headers=world.h("ann")).status_code == 404
    assert world.client.get(f"{STORES}/nonsense", headers=world.h("ann")).status_code == 404
    taken = _create(world, "ann")
    assert taken.status_code == 409 and taken.json()["code"] == "memory_store_name_conflict"
    bad = world.client.post(STORES, json={"name": "x", "embedding_model": "test:other"}, headers=world.h("ann"))
    assert bad.status_code == 422 and bad.json()["code"] == "embedding_model_not_allowed"
    assert world.client.post(STORES, json={"name": " ", "embedding_model": MODEL}, headers=world.h("ann")).status_code == 422


def test_a_change_needs_edit_and_the_current_etag(world: World):
    store_id = _store(world)
    url = f"{STORES}/{store_id}"
    assert world.client.patch(url, json={"name": "x"}, headers=world.h("vic")).status_code == 403
    done = world.client.patch(url, json={"description": "team facts"}, headers={**world.h("eve"), "If-Match": '"1"'})
    assert done.status_code == 200, done.text
    assert done.headers["etag"] == '"2"' and done.json()["description"] == "team facts" and done.json()["name"] == "facts"
    stale = world.client.patch(url, json={"name": "late"}, headers={**world.h("eve"), "If-Match": '"1"'})
    assert stale.status_code == 412 and stale.json()["code"] == "revision_mismatch"
    assert stale.json()["current"]["revision"] == 2 and stale.headers["etag"] == '"2"'
    cleared = world.client.patch(url, json={"description": None}, headers={**world.h("eve"), "If-Match": '"2"'})
    assert cleared.json()["description"] is None

    assert world.client.post(f"{url}/archive", headers=world.h("eve")).status_code == 403  # not eve's own store
    archived = world.client.post(f"{url}/archive", headers=world.h("ann"))
    assert archived.status_code == 200 and archived.json()["archived"] is True
    assert _names(world, "ann") == [] and _names(world, "ann", "?include_archived=true") == ["facts"]


def test_the_list_holds_only_what_the_caller_may_read(world: World):
    one = _store(world, name="one")
    _store(world, name="two")
    assert _names(world, "vic") == ["one", "two"]
    assert _names(world, "zed") == []
    world.grant("zed", "viewer", "memory_store", one)
    assert _names(world, "zed") == ["one"]
    world.use(DenyAll())
    assert _names(world, "ann") == []
    assert _create(world, "ann", "three").status_code in (403, 404)
    for method, suffix in (("get", ""), ("patch", ""), ("post", "/archive"), ("get", "/records")):
        kwargs = {"json": {"name": "z"}} if method == "patch" else {}
        r = getattr(world.client, method)(f"{STORES}/{one}{suffix}", headers=world.h("ann"), **kwargs)
        assert r.status_code == 404, (method, suffix, r.text)


# ------------------------------------------------------------------------------------------ records


def test_records_are_listed_read_and_forgotten_and_never_written_here(world: World):
    store_id, other = _store(world), _store(world, name="other")
    first = _write(world, store_id, "first", subject="ana")
    second = _write(world, store_id, "second")
    third = _write(world, store_id, "third", supersedes=second)
    url = f"{STORES}/{store_id}/records"

    page = world.client.get(f"{url}?limit=1", headers=world.h("vic")).json()
    assert [r["content"] for r in page["items"]] == ["third"] and page["next_cursor"]
    rest = world.client.get(f"{url}?limit=5&cursor={page['next_cursor']}", headers=world.h("vic")).json()
    assert [r["content"] for r in rest["items"]] == ["first"] and rest["next_cursor"] is None
    all_ = world.client.get(f"{url}?include_inactive=true", headers=world.h("vic")).json()["items"]
    assert [(r["content"], r["active"], r["superseded_by"]) for r in all_] == [
        ("third", True, None), ("second", False, third), ("first", True, None)]
    mine = world.client.get(f"{url}?subject=ana", headers=world.h("vic")).json()["items"]
    assert [r["id"] for r in mine] == [first]
    one = world.client.get(f"{url}/{first}", headers=world.h("vic")).json()
    assert (one["content"], one["writer_kind"], one["writer_id"], one["trust"]) == ("first", "agent", "agent-1", "internal")
    assert "embedding" not in one and "idempotency_key" not in one
    assert world.client.get(f"{url}?cursor=garbage", headers=world.h("vic")).status_code == 422
    assert world.client.get(f"{url}?subject=has%20space", headers=world.h("vic")).status_code == 422

    assert world.client.get(url, headers=world.h("zed")).status_code == 404
    assert world.client.get(f"{url}/{uuid.uuid4()}", headers=world.h("ann")).status_code == 404
    assert world.client.get(f"{STORES}/{other}/records/{first}", headers=world.h("ann")).status_code == 404
    assert world.client.delete(f"{url}/{first}", headers=world.h("vic")).status_code == 403
    assert world.client.delete(f"{STORES}/{other}/records/{first}", headers=world.h("ann")).status_code == 404
    assert world.client.delete(f"{url}/{first}", headers=world.h("eve")).status_code == 204
    assert world.client.delete(f"{url}/{first}", headers=world.h("eve")).status_code == 204  # already forgotten
    gone = world.client.get(f"{url}/{first}", headers=world.h("vic")).json()
    assert gone["active"] is False and gone["invalidated_at"] and gone["content"] == "first"  # a tombstone
    assert world.client.post(url, json={"content": "x"}, headers=world.h("ann")).status_code == 405


def test_forgetting_a_resource_deletes_its_shared_records(world: World):
    store_id = _store(world)
    _write(world, store_id, "about ana", subject="ana")
    _write(world, store_id, "about bo", subject="bo")
    r = world.client.delete(f"{API}/memory/resources/ana", headers=world.h("ann"))
    assert r.status_code == 200, r.text
    assert r.json()["shared_records_deleted"] == 1
    items = world.client.get(f"{STORES}/{store_id}/records?include_inactive=true", headers=world.h("ann")).json()["items"]
    assert [i["content"] for i in items] == ["about bo"]


# ------------------------------------------------------------------------------------------ agent grants


def _agent(w: World, *shared: dict, user: str = "ann") -> str:
    spec = {**AGENT_SPEC, "name": f"A{uuid.uuid4().hex[:6]}"}
    if shared:
        spec["memory"] = {"shared": list(shared)}
    r = w.client.post(f"{API}/agents", json={"spec": spec}, headers=w.h(user))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _grants(w: World, agent_id: str, user: str = "ann") -> list[tuple]:
    body = w.client.get(f"{API}/agents/{agent_id}/access", headers=w.h(user)).json()
    return [(g["kind"], g["name"], g.get("access"), g["used_by_latest"]) for g in body["grants"]]


def test_an_admin_grants_an_agent_read_or_write(world: World):
    store_id = _store(world, "eve")
    agent_id = _agent(world)
    url = f"{API}/agents/{agent_id}"
    body = {"kind": "memory_store", "name": "facts"}
    assert world.client.post(f"{url}/grants", json=body, headers=world.h("eve")).status_code == 403  # even the owner
    done = world.client.post(f"{url}/grants", json=body, headers=world.h("ann"))
    assert done.status_code == 200, done.text
    assert done.json() == {"kind": "memory_store", "id": store_id, "name": "facts", "access": "read"}
    assert _grants(world, agent_id) == [("memory_store", "facts", "read", None)]
    again = world.client.post(f"{url}/grants", json={**body, "name": store_id, "access": "write"}, headers=world.h("ann"))
    assert again.status_code == 200 and again.json()["access"] == "write"
    assert _grants(world, agent_id) == [("memory_store", "facts", "write", None)]
    options = world.client.get(f"{url}/access", headers=world.h("ann")).json()["options"]
    assert options["memory_stores"] == ["facts"]

    used = world.client.get(f"{API}/iam/access/memory_store/{store_id}", headers=world.h("ann")).json()
    assert used["used_by"] == [{"kind": "agent", "id": agent_id}]
    assert {"owner", "editor", "viewer"} <= {r["relation"] for r in used["relations"]}
    why = world.client.get(f"{API}/iam/explain?kind=memory_store&id={store_id}&action=read", headers=world.h("vic"))
    assert why.status_code == 200 and why.json()["decisions"][0]["allowed"] is True, why.text

    assert world.client.post(f"{url}/grants", json={**body, "name": "nope"}, headers=world.h("ann")).status_code == 404
    assert world.client.post(f"{url}/grants", json={"kind": "secret", "name": "x", "access": "write"}, headers=world.h("ann")).status_code == 422
    workflow_id = world.seed()[1]
    refused = world.client.post(f"{API}/workflows/{workflow_id}/grants", json=body, headers=world.h("ann"))
    assert refused.status_code == 422 and refused.json()["code"] == "invalid_subject"

    assert world.client.delete(f"{url}/grants?kind=memory_store&name=facts", headers=world.h("eve")).status_code == 403
    assert world.client.delete(f"{url}/grants?kind=memory_store&name=facts", headers=world.h("ann")).status_code == 204
    assert _grants(world, agent_id) == []
    assert world.client.post(f"{STORES}/{store_id}/archive", headers=world.h("ann")).status_code == 200
    late = world.client.post(f"{url}/grants", json=body, headers=world.h("ann"))
    assert late.status_code == 422 and late.json()["code"] == "memory_store_archived"


def test_a_publish_that_newly_uses_a_store_is_an_admins_approval_and_that_approval_is_the_grant(world: World):
    store_id = _store(world)
    agent_id = _agent(world, {"store_id": store_id}, user="eve")
    url = f"{API}/agents/{agent_id}"
    card = world.client.get(f"{url}/publish-grants", headers=world.h("eve")).json()
    assert card["newly_uses"] == {"mcp_servers": [], "secrets": [], "memory_stores": [{"name": "facts", "mode": "read"}]}
    assert card["can_approve"] is False and "memory store `facts` (read)" in card["message"]
    refused = world.client.post(f"{url}/versions", headers=world.h("eve"))
    assert refused.status_code == 403 and "an admin must approve" in refused.json()["detail"]
    assert world.client.post(f"{url}/versions", headers=world.h("ann")).status_code == 201
    assert _grants(world, agent_id) == [("memory_store", "facts", "read", True)]
    renamed = {**AGENT_SPEC, "name": "Reader", "memory": {"shared": [{"store_id": store_id}]}}
    assert world.client.patch(url, json={"spec": renamed}, headers=world.h("eve")).status_code == 200
    assert world.client.post(f"{url}/versions", headers=world.h("eve")).status_code == 201  # nothing newly used

    # Asking to write is newly using the store; reading is covered by a write grant.
    writing = {**AGENT_SPEC, "name": "Writer", "memory": {"shared": [{"store_id": store_id, "mode": "read_write"}]}}
    assert world.client.patch(url, json={"spec": writing}, headers=world.h("eve")).status_code == 200
    card = world.client.get(f"{url}/publish-grants", headers=world.h("eve")).json()
    assert card["newly_uses"]["memory_stores"] == [{"name": "facts", "mode": "read_write"}]
    assert "(read and write)" in card["message"]
    assert world.client.post(f"{url}/versions", headers=world.h("eve")).status_code == 403
    assert world.client.post(f"{url}/versions", headers=world.h("ann")).status_code == 201
    assert _grants(world, agent_id) == [("memory_store", "facts", "write", True)]
    reading = {**writing, "memory": {"shared": [{"store_id": store_id, "mode": "read"}]}}
    assert world.client.patch(url, json={"spec": reading}, headers=world.h("eve")).status_code == 200
    assert world.client.get(f"{url}/publish-grants", headers=world.h("eve")).json()["newly_uses"] == {"mcp_servers": [], "secrets": []}


def test_a_publish_naming_a_store_the_tenant_does_not_have_is_refused(world: World):
    agent_id = _agent(world, {"store_id": str(uuid.uuid4())})
    r = world.client.post(f"{API}/agents/{agent_id}/versions", headers=world.h("ann"))
    assert r.status_code == 422 and "does not exist in this tenant" in r.json()["detail"]


def test_without_grants_the_store_behaves_like_any_resource(world: World):
    world.use(AllowAll())
    store_id = _store(world)
    agent_id = _agent(world, {"store_id": store_id, "mode": "read_write"})
    assert world.client.post(f"{API}/agents/{agent_id}/versions", headers=world.h("eve")).status_code == 201
    assert _names(world, "vic") == ["facts"]
    r = world.client.post(f"{API}/agents/{agent_id}/grants", json={"kind": "memory_store", "name": "facts"}, headers=world.h("ann"))
    assert r.status_code == 503
