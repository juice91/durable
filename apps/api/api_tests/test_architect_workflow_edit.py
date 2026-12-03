"""Editing an Architect-made workflow in the page's form: GET /architect/workflows/{id} restates the stored draft in the
restricted format, and POST /architect/workflows saves it back over the revision that was read."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import text

from .run_helpers import requires_pg
from .test_architect_api import API, SPEC, _no_hang, api, save  # noqa: F401 - the fixtures

pytestmark = requires_pg

FLOW = {"name": "Greet flow", "id": "greet-flow", "description": "Says hello.", "input_description": "A name.", "steps": [
    {"kind": "agent", "id": "hi", "agent": "greeter", "prompt": "Greet {{input}}"},
    {"kind": "tool", "id": "stamp", "tool": "clock.now", "params": {}},
]}


def save_flow(client, h, spec=FLOW, **extra):
    return client.post(f"{API}/architect/workflows", json={"spec": spec, "publish": False, **extra}, headers=h)


def read(client, h, ref="greet-flow"):
    return client.get(f"{API}/architect/workflows/{ref}", headers=h)


def made(api) -> tuple[Any, Any, str, dict[str, str], dict[str, Any]]:
    client, app, _, tenant_of = api
    tenant, h = tenant_of("alice")
    assert save(client, h, publish=True).status_code == 200  # greeter v1
    r = save_flow(client, h)
    assert r.status_code == 200, r.text
    return client, app, tenant, h, r.json()


def set_draft(app, workflow_id: str, expression: str) -> None:
    """Change the stored draft the way another writer would: the revision moves on."""
    with app.state.database_engine.begin() as conn:
        conn.execute(text(f"UPDATE workflows SET draft_spec = {expression}, revision = revision + 1 WHERE id = :i"),
                     {"i": workflow_id})


def test_the_draft_is_read_back_in_the_forms_format_by_slug_and_by_row_id(api):
    client, _, _, h, saved = made(api)
    for ref in ("greet-flow", saved["workflow_id"]):
        r = read(client, h, ref)
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["id"], body["workflow_id"]) == ("greet-flow", saved["workflow_id"])
        assert (body["version"], body["revision"], body["archived"]) == (None, saved["revision"], False)
        spec = body["spec"]
        assert (spec["name"], spec["id"], spec["input_description"]) == ("Greet flow", "greet-flow", "A name.")
        assert [(s["kind"], s["id"]) for s in spec["steps"]] == [("agent", "hi"), ("tool", "stamp")]
        assert (spec["steps"][0]["agent"], spec["steps"][0]["prompt"]) == ("greeter", "Greet {{input}}")


def test_saving_the_read_definition_updates_the_same_workflow(api):
    client, app, tenant, h, saved = made(api)
    body = read(client, h).json()
    spec = body["spec"]
    spec["steps"][1] = {"kind": "tool", "id": "stamp", "tool": "json.query", "params": {"data": "{{previous}}", "expression": "a"}}
    r = save_flow(client, h, spec, expected_revision=body["revision"])
    assert r.status_code == 200, r.text
    assert r.json()["workflow_id"] == saved["workflow_id"] and r.json()["revision"] == body["revision"] + 1
    assert read(client, h).json()["spec"]["steps"][1]["tool"] == "json.query"
    with app.state.database_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM workflows WHERE tenant_id = :t"), {"t": tenant}).scalar() == 1


def test_a_draft_changed_since_it_was_read_is_not_overwritten(api):
    client, app, _, h, saved = made(api)
    seen = read(client, h).json()
    set_draft(app, saved["workflow_id"], "jsonb_set(draft_spec, '{description}', '\"Changed elsewhere.\"')")
    r = save_flow(client, h, seen["spec"], expected_revision=seen["revision"])
    assert r.status_code == 409, r.text
    assert (r.json()["code"], r.json()["current_revision"], r.json()["latest_version"]) == (
        "revision_mismatch", seen["revision"] + 1, None)
    assert read(client, h).json()["spec"]["description"] == "Changed elsewhere."
    r = save_flow(client, h, seen["spec"], expected_revision=r.json()["current_revision"])
    assert r.status_code == 200, r.text


def test_a_revision_for_a_workflow_that_is_not_there_is_refused(api):
    client, _, _, h, _ = made(api)
    r = save_flow(client, h, {**FLOW, "id": "another-flow"}, expected_revision=1)
    assert r.status_code == 409 and r.json()["code"] == "revision_mismatch", r.text
    assert read(client, h, "another-flow").status_code == 404


def test_publishing_from_the_read_definition_returns_the_new_revision(api):
    client, _, _, h, _ = made(api)
    seen = read(client, h).json()
    r = client.post(f"{API}/architect/workflows",
                    json={"spec": seen["spec"], "publish": True, "expected_revision": seen["revision"]}, headers=h)
    assert r.status_code == 200, r.text
    after = read(client, h).json()
    assert (after["version"], after["revision"]) == (1, r.json()["revision"])


def test_a_save_keeps_the_permissions_and_cost_cap_the_form_has_no_fields_for(api):
    client, app, _, h, saved = made(api)
    set_draft(app, saved["workflow_id"],
              "draft_spec || '{\"limits\": {\"max_cost_usd\": \"2\"}, \"permissions\": {\"tools\": [\"clock.now\"]}}'")
    seen = read(client, h).json()
    assert save_flow(client, h, seen["spec"], expected_revision=seen["revision"]).status_code == 200
    stored = client.get(f"{API}/workflows/{saved['workflow_id']}", headers=h).json()["draft_spec"]
    assert stored["permissions"] == {"tools": ["clock.now"]} and stored["limits"] == {"max_cost_usd": "2"}


def test_a_draft_the_format_cannot_say_is_not_editable(api):
    client, app, _, h, saved = made(api)
    set_draft(app, saved["workflow_id"], "jsonb_set(draft_spec, '{steps,0,version}', '1')")
    r = read(client, h)
    assert r.status_code == 422 and r.json()["code"] == "not_editable", r.text
    assert "hi" in r.json()["detail"]


def test_an_archived_workflow_reads_as_archived(api):
    client, _, _, h, saved = made(api)
    r = client.post(f"{API}/workflows/{saved['workflow_id']}/archive", json={"archived": True}, headers=h)
    assert r.status_code == 200, r.text
    assert read(client, h).json()["archived"] is True


def test_only_this_tenants_architect_made_workflows_are_read(api):
    client, _, _, h, saved = made(api)
    _, other = api[3]("mallory")
    assert read(client, other, saved["workflow_id"]).status_code == 404
    assert read(client, other).status_code == 404
    hand = client.post(f"{API}/workflows", headers=h, json={"spec": client.get(
        f"{API}/workflows/{saved['workflow_id']}", headers=h).json()["draft_spec"]})
    assert hand.status_code == 201, hand.text
    for ref in (hand.json()["id"], str(uuid.uuid4()), "no-such-flow"):
        r = read(client, h, ref)
        assert r.status_code == 404 and r.json()["code"] == "not_found", r.text


assert SPEC["id"] == "greeter"  # the agent `save` writes
