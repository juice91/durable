"""`AgentSpec.secrets` over the real API on Postgres (docs/iam.md, "Publish is the grant"): publishing grants a declared
name, and a name the agent cannot use is warned about. The policy is the real `OpenFgaPolicy` over `ModelServer`."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from eap_db.testing import delete_tenant_rows
from eap_secrets import KEY_ENV, generate_key

from eap_api.services.agent_grants_backfill import build_report, render_table
from eap_api.services.authz import AuthzService

from .iam_model_engine import AllowAll
from .test_agent_grants_api import _approval_service
from .test_iam_p2b_wave1 import API, World
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401
from .test_workflow_runs_api import AGENT_SPEC

VALUE = "fake-not-a-real-credential-0001"


@pytest.fixture
def world(_wave1_world):  # noqa: F811
    _wave1_world.use(_wave1_world.engine)
    yield _wave1_world
    with _wave1_world.app.state.database_engine.begin() as conn:
        delete_tenant_rows(conn, _wave1_world.tenant, "integration_oauth_clients", "tenant_secrets")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(KEY_ENV, generate_key())
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")


def _secret(w: World, name: str) -> None:
    assert w.client.put(f"{API}/secrets/{name}", json={"value": VALUE}, headers=w.h("ann")).status_code == 200


def _reserve(w: World, name: str) -> None:
    """`name` becomes the client secret of an OAuth client."""
    _secret(w, name)
    body = {"client_id": "fake-client", "client_secret_ref": f"secret:{name}"}
    r = w.client.put(f"{API}/oauth-clients/google", json=body, headers=w.h("ann"))
    assert r.status_code == 200, r.text


def _spec(**over) -> dict:
    return {**AGENT_SPEC, "name": f"S{uuid.uuid4().hex[:6]}", **over}


def _agent(w: World, user: str = "ann", **over) -> tuple[str, dict]:
    r = w.client.post(f"{API}/agents", json={"spec": _spec(**over)}, headers=w.h(user))
    assert r.status_code == 201, r.text
    return r.json()["id"], r.json()


def _codes(body: dict) -> list[tuple[str, str]]:
    return [(x["code"], x["path"]) for x in body.get("warnings", [])]


def _granted(w: World, agent_id: str) -> list[str]:
    access = w.client.get(f"{API}/agents/{agent_id}/access", headers=w.h("ann")).json()
    return [g["name"] for g in access["grants"] if g["kind"] == "secret"]


def test_publishing_a_declared_secret_is_an_admins_approval_and_grants_it(world: World):
    _secret(world, "crm_token")
    agent_id, created = _agent(world, user="eve", secrets=["crm_token"])
    url = f"{API}/agents/{agent_id}"
    assert "warnings" not in created  # declared: not yet granted, and nothing to warn about

    card = world.client.get(f"{url}/publish-grants", headers=world.h("eve")).json()
    assert card["newly_uses"]["secrets"] == ["crm_token"] and card["can_approve"] is False and "warnings" not in card
    refused = world.client.post(f"{url}/versions", headers=world.h("eve"))
    assert refused.status_code == 403 and "secret `crm_token`" in refused.json()["detail"]
    assert _granted(world, agent_id) == []

    done = world.client.post(f"{url}/versions", headers=world.h("ann"))
    assert done.status_code == 201, done.text
    assert done.json()["spec"]["secrets"] == ["crm_token"] and done.json()["warnings"] == []
    assert _granted(world, agent_id) == ["crm_token"]

    again = world.client.get(f"{url}/publish-grants", headers=world.h("eve")).json()
    assert again["newly_uses"]["secrets"] == [] and again["message"] is None
    renamed = _spec(secrets=["crm_token"])
    assert world.client.patch(url, json={"spec": renamed}, headers=world.h("eve")).status_code == 200
    assert world.client.post(f"{url}/versions", headers=world.h("eve")).status_code == 201

    usages = world.client.get(f"{API}/secrets/crm_token/usages", headers=world.h("ann")).json()
    assert [u["id"] for u in usages["usages"]] == [agent_id] and usages["unused"] is False
    world.use(AllowAll())  # the report's own right is not what is tested here
    report = world.client.get(f"{API}/iam/implied-permissions", headers=world.h("ann")).json()
    (item,) = [i for i in report["items"] if i["id"] == agent_id]
    assert item["implied"]["secrets"] == ["crm_token"]


def test_an_older_version_that_only_declares_a_secret_is_still_a_usage(world: World):
    _secret(world, "old_key")
    agent_id, _ = _agent(world, secrets=["old_key"])
    url = f"{API}/agents/{agent_id}"
    assert world.client.post(f"{url}/versions", headers=world.h("ann")).status_code == 201
    assert world.client.patch(url, json={"spec": _spec()}, headers=world.h("ann")).status_code == 200
    assert world.client.post(f"{url}/versions", headers=world.h("ann")).status_code == 201
    usages = world.client.get(f"{API}/secrets/old_key/usages", headers=world.h("ann")).json()["usages"]
    assert [(u["id"], u["versions"]) for u in usages] == [(agent_id, [1])]


def test_unknown_reserved_and_prose_only_names_warn_and_grant_nothing(world: World):
    _secret(world, "prose_key")
    _reserve(world, "kept_key")
    agent_id, created = _agent(
        world, secrets=["ghost", "kept_key"], instructions="Call it with secret:prose_key.")
    url = f"{API}/agents/{agent_id}"
    expected = [
        ("secret_not_found", "secrets.ghost"), ("secret_reserved", "secrets.kept_key"),
        ("secret_only_in_instructions", "instructions.prose_key"),
    ]
    assert _codes(created) == expected
    assert _codes(world.client.get(url, headers=world.h("vic")).json()) == expected
    card = world.client.get(f"{url}/publish-grants", headers=world.h("ann")).json()
    assert _codes(card) == expected and card["newly_uses"]["secrets"] == [] and card["message"] is None
    assert VALUE not in str(card)

    done = world.client.post(f"{url}/versions", headers=world.h("eve"))  # warnings block nothing
    assert done.status_code == 201, done.text
    assert _codes(done.json()) == expected
    assert _granted(world, agent_id) == []


def test_a_reserved_literal_reference_is_not_granted_by_a_publish(world: World):
    _reserve(world, "kept_key")
    agent_id, _ = _agent(world, context_fields=[], output={"json_schema": {
        "type": "object", "properties": {"k": {"type": "string", "description": "secret:kept_key"}}}})
    url = f"{API}/agents/{agent_id}"
    card = world.client.get(f"{url}/publish-grants", headers=world.h("ann")).json()
    assert card["newly_uses"]["secrets"] == [] and _codes(card) == [("secret_reserved", "refs.kept_key")]
    assert world.client.post(f"{url}/versions", headers=world.h("ann")).status_code == 201
    assert _granted(world, agent_id) == []


def test_the_prose_warning_goes_once_the_name_is_declared_or_granted(world: World):
    _secret(world, "prose_key")
    agent_id, created = _agent(world, instructions="Use secret:prose_key")
    url = f"{API}/agents/{agent_id}"
    assert _codes(created) == [("secret_only_in_instructions", "instructions.prose_key")]
    grant = {"kind": "secret", "name": "prose_key"}
    assert world.client.post(f"{url}/grants", json=grant, headers=world.h("ann")).status_code == 200
    assert "warnings" not in world.client.get(url, headers=world.h("ann")).json()
    assert world.client.delete(f"{url}/grants?kind=secret&name=prose_key", headers=world.h("ann")).status_code == 204
    patched = world.client.patch(
        url, json={"spec": _spec(instructions="Use secret:prose_key", secrets=["prose_key"])}, headers=world.h("ann"))
    assert patched.status_code == 200 and "warnings" not in patched.json()


def test_an_engine_without_grants_gives_no_prose_warning(world: World):
    _secret(world, "prose_key")
    world.use(AllowAll())
    agent_id, created = _agent(world, instructions="Use secret:prose_key", secrets=["ghost"])
    assert _codes(created) == [("secret_not_found", "secrets.ghost")]  # it does not exist whatever the engine
    card = world.client.get(f"{API}/agents/{agent_id}/publish-grants", headers=world.h("ann")).json()
    assert "warnings" not in card


def test_no_prose_warning_while_grants_are_not_enforced(world: World, monkeypatch):
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "0")
    _secret(world, "prose_key")
    _, created = _agent(world, instructions="Use secret:prose_key")
    assert "warnings" not in created


def test_the_publish_approval_card_carries_the_warning(world: World, monkeypatch):
    _secret(world, "prose_key")
    service, agent_id, _seen, session = _approval_service(world, "ann", monkeypatch)
    patched = world.client.patch(
        f"{API}/agents/{agent_id}", json={"spec": _spec(instructions="Use secret:prose_key")}, headers=world.h("ann"))
    assert patched.status_code == 200, patched.text
    item = service.get(world.tenant, uuid.uuid4(), "tool", "call_1")
    assert _codes(item["grants"]) == [("secret_only_in_instructions", "instructions.prose_key")]
    assert item["grants"]["message"] is None and item["grants"]["can_approve"] is True
    session.close()


def test_the_architect_page_save_keeps_declared_secrets_and_warns(world: World):
    _secret(world, "prose_key")
    spec = {"name": "Keeper", "id": "keeper", "instructions": "Use secret:prose_key.", "model": "test:echo",
            "secrets": ["ghost"]}

    def save(body: dict, version: int | None = None) -> dict:
        r = world.client.post(
            f"{API}/architect/agents", json={"spec": body, "publish": False, "expected_version": version},
            headers=world.h("ann"))
        assert r.status_code == 200, r.text
        return r.json()

    first = save(spec)
    assert _codes(first) == [("secret_not_found", "secrets.ghost"), ("secret_only_in_instructions", "instructions.prose_key")]
    url = f"{API}/agents/{first['agent_id']}"
    assert world.client.get(url, headers=world.h("ann")).json()["draft_spec"]["secrets"] == ["ghost"]
    again = {k: v for k, v in spec.items() if k != "secrets"}  # a save that does not state them keeps them
    assert _codes(save(again)) == _codes(first)
    assert world.client.get(url, headers=world.h("ann")).json()["draft_spec"]["secrets"] == ["ghost"]
    save({**spec, "secrets": []})
    assert "secrets" not in world.client.get(url, headers=world.h("ann")).json()["draft_spec"]


def test_the_backfill_does_not_grant_a_reserved_secret(world: World):
    _reserve(world, "kept_key")
    world.use(AllowAll())
    agent_id, _ = _agent(world, secrets=["kept_key"])
    assert world.client.post(f"{API}/agents/{agent_id}/versions", headers=world.h("ann")).status_code == 201
    engine = world.app.state.database_engine
    report = asyncio.run(build_report(engine, AuthzService(world.engine), world.tenant))
    (item,) = [i for i in report["items"] if i["id"] == agent_id]
    assert item["grants"] == [] and item["dangling"] == [
        {"kind": "secret", "name": "kept_key", "versions": [1], "reserved": True}]
    assert "reserved for an OAuth client" in render_table(report)
