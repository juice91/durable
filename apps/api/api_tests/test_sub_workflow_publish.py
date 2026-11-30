"""Publishing a workflow with `workflow` steps (a sub-workflow): the child must be published and not archived, no
cycle, a bounded nesting depth, and its input checked against the child's input schema where the spec's literals allow."""

from __future__ import annotations

import uuid
from typing import Any

from .conftest import get_auth_header
from .run_helpers import requires_pg

BASE = "/api/v1/workflows"
TENANT_USER = ("tenant-subwf", "alice")
INPUT = {
    "type": "object",
    "properties": {"q": {"type": "string"}, "n": {"type": "integer"}},
    "required": ["q"],
    "additionalProperties": False,
}


def _auth() -> dict[str, str]:
    return get_auth_header(*TENANT_USER)


def _leaf(name: str = "Child") -> dict[str, Any]:
    return {"name": name, "input_schema": INPUT, "start": "a",
            "steps": [{"id": "a", "type": "tool", "tool_id": "clock.now", "input": {}}]}


def _parent(child: str, name: str = "Parent", version: int | None = None, **inp: Any) -> dict[str, Any]:
    step = {"id": "call", "type": "workflow", "workflow_id": child, "version": version,
            "input": inp or {"q": {"$ref": "input.q"}}}
    return {"name": name, "input_schema": INPUT, "start": "call", "steps": [step]}


def _create(client, spec) -> str:
    created = client.post(BASE, json={"spec": spec}, headers=_auth())
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _publish(client, workflow_id: str):
    return client.post(f"{BASE}/{workflow_id}/versions", headers=_auth())


def _published(client, spec) -> str:
    workflow_id = _create(client, spec)
    done = _publish(client, workflow_id)
    assert done.status_code == 201, done.text
    return workflow_id


def _update(client, workflow_id: str, spec) -> None:
    done = client.patch(f"{BASE}/{workflow_id}", json={"spec": spec}, headers=_auth())
    assert done.status_code == 200, done.text


def _refused(client, spec) -> str:
    resp = _publish(client, _create(client, spec))
    assert resp.status_code == 422, resp.text
    return resp.json()["detail"]


@requires_pg
def test_a_published_child_is_accepted_pinned_and_unpinned(client):
    child = _published(client, _leaf())
    assert _publish(client, _create(client, _parent(child))).status_code == 201
    assert _publish(client, _create(client, _parent(child, version=1))).status_code == 201


@requires_pg
def test_missing_draft_only_and_unknown_version_are_refused(client):
    missing = str(uuid.uuid4())
    assert f"step 'call': workflow '{missing}' was not found" in _refused(client, _parent(missing))
    draft = _create(client, _leaf("Draft only"))
    assert "has no published version" in _refused(client, _parent(draft))
    child = _published(client, _leaf())
    assert "has no published version 7" in _refused(client, _parent(child, version=7))


@requires_pg
def test_another_tenants_workflow_reads_as_missing(client):
    other = get_auth_header("tenant-subwf-other", "bob")
    made = client.post(BASE, json={"spec": _leaf("Theirs")}, headers=other).json()["id"]
    assert client.post(f"{BASE}/{made}/versions", headers=other).status_code == 201
    assert f"workflow '{made}' was not found" in _refused(client, _parent(made))


@requires_pg
def test_an_archived_child_is_refused(client):
    child = _published(client, _leaf())
    assert client.post(f"{BASE}/{child}/archive", headers=_auth()).status_code == 200
    assert "is archived" in _refused(client, _parent(child))


@requires_pg
def test_a_workflow_may_not_call_itself(client):
    wid = _published(client, _leaf("Self"))
    _update(client, wid, _parent(wid, name="Self"))
    resp = _publish(client, wid)
    assert resp.status_code == 422 and "workflow_cycle" in resp.json()["detail"], resp.text


@requires_pg
def test_a_cycle_through_another_workflow_is_refused(client):
    a = _published(client, _leaf("A"))
    b = _published(client, _parent(a, name="B"))
    c = _published(client, _parent(b, name="C"))
    _update(client, a, _parent(c, name="A"))
    resp = _publish(client, a)
    detail = resp.json()["detail"]
    assert resp.status_code == 422 and "workflow_cycle" in detail and "A -> C -> B -> A" in detail, detail


@requires_pg
def test_nesting_deeper_than_the_limit_is_refused(client, monkeypatch):
    monkeypatch.setenv("EAP_WORKFLOW_MAX_DEPTH", "2")
    leaf = _published(client, _leaf("L0"))
    one = _published(client, _parent(leaf, name="L1"))
    two = _published(client, _parent(one, name="L2"))
    assert "workflow_depth_exceeded" in _refused(client, _parent(two, name="L3"))


@requires_pg
def test_input_literals_are_checked_against_the_child_schema(client):
    child = _published(client, _leaf())
    detail = _refused(client, _parent(child, q=5))
    assert "step 'call': input 'q' does not match the input schema" in detail and "'type'" in detail
    assert "'required'" in _refused(client, _parent(child, n=1))
    assert "'additionalProperties'" in _refused(client, _parent(child, q="x", extra=1))
    # A marker's value is only known at run time: it is never refused, and does not hide a literal beside it.
    ok = _parent(child, q={"$ref": "input.q"}, n={"$ref": "input.n"})
    assert _publish(client, _create(client, ok)).status_code == 201
    assert "input 'n'" in _refused(client, _parent(child, q={"$ref": "input.q"}, n="many"))


@requires_pg
def test_a_restore_is_checked_too(client):
    child = _published(client, _leaf())
    parent = _published(client, _parent(child))
    _update(client, parent, _leaf("Parent"))
    assert _publish(client, parent).status_code == 201
    assert client.post(f"{BASE}/{child}/archive", headers=_auth()).status_code == 200
    resp = client.post(f"{BASE}/{parent}/versions/1/restore", json={}, headers=_auth())
    assert resp.status_code == 422 and "is archived" in resp.json()["detail"], resp.text


@requires_pg
def test_starting_a_run_refuses_a_child_archived_since(client):
    child = _published(client, _leaf())
    parent = _published(client, _parent(child))
    assert client.post(f"{BASE}/{child}/archive", headers=_auth()).status_code == 200
    resp = client.post(f"{BASE}/{parent}/runs", json={"input": {"q": "x"}}, headers=_auth())
    assert resp.status_code == 422 and "is archived" in str(resp.json()["detail"]), resp.text
