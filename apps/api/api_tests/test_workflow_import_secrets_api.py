"""Confirming secrets and e-mail inputs of an import (docs/workflows/import.md): the preview keeps the detected values
server-side, sealed and short-lived, never answers them; create stores only what a person ticked; addresses become
workflow inputs and stay nowhere else."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from eap_run_store.secrets import SecretStore
from eap_secrets import load_keyring

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401 - roles

BASE = "/workflow-imports"
FIRST = "CANARY-secret-one-5511"
SECOND = "CANARY-secret-two-6622"
ADDRESS = "canary.person@canary-mail.test"
SESSIONS = "workflow_import_sessions"
TABLES = ("workflow_imports", "agents", "workflows", "tenant_secrets", SESSIONS)


def _node(name: str, kind: str, parameters: dict) -> dict:
    return {"id": name, "name": name, "type": f"n8n-nodes-base.{kind}", "typeVersion": 1, "position": [0, 0],
            "parameters": parameters}


def source() -> str:
    """Two requests with a literal key each, one of which posts an address."""
    nodes = [
        _node("Start", "manualTrigger", {}),
        _node("Get", "httpRequest", {
            "url": "https://api.example.com/items", "sendHeaders": True,
            "headerParameters": {"parameters": [{"name": "X-Api-Key", "value": FIRST}]}}),
        _node("Send", "httpRequest", {
            "method": "POST", "url": "https://api.example.com/notify", "sendHeaders": True,
            "headerParameters": {"parameters": [{"name": "X-Token", "value": SECOND}]}, "sendBody": True,
            "specifyBody": "json", "jsonBody": json.dumps({"notify_to": ADDRESS})}),
    ]
    links = {a: {"main": [[{"node": b, "type": "main", "index": 0}]]}
             for a, b in (("Start", "Get"), ("Get", "Send"))}
    return json.dumps({"name": "Secret import", "nodes": nodes, "connections": links})


@pytest.fixture
def tenants(world, secrets_key, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:echo")
    made = [world.tenant_of(), world.tenant_of()]
    yield made
    for tenant_id, _ in made:
        for table in (SESSIONS, "tenant_secrets", "workflow_imports", "agent_versions", "agents", "workflow_versions",
                      "workflows", "audit_log", "api_keys"):
            world.sql(f"DELETE FROM {table} WHERE tenant_id = :t", t=tenant_id)


def count(world, tenant_id: str, table: str) -> int:  # noqa: F811
    return world.sql(f"SELECT count(*) FROM {table} WHERE tenant_id = :t", t=tenant_id)[0][0]


def preview(client, headers, content: str | None = None) -> dict:
    got = client.post(f"{BASE}/preview", json={"content": content or source()}, headers=headers)
    assert got.status_code == 200, got.text
    return got.json()


def create(client, headers, found: dict, secrets: list | None = None, **body):
    body = {"content": source(), "attest": True, "session_id": found.get("session_id"),
            "secrets": secrets or [], **body}
    return client.post(BASE, json=body, headers=headers)


def pick(found: dict, index: int, name: str, **extra) -> dict:
    return {"key": found["secrets"][index]["key"], "name": name, **extra}


def value_of(world, tenant_id: str, name: str) -> str | None:  # noqa: F811
    return SecretStore(world.app.state.database_engine, load_keyring()).resolve(tenant_id, name)


def everything_stored(world, tenant_id: str) -> str:  # noqa: F811
    """The tenant's rows an import may write, as text."""
    rows = []
    for table in ("workflow_imports", "agents", "workflows", "audit_log", SESSIONS, "tenant_secrets"):
        rows += [r[0] for r in world.sql(f"SELECT CAST(x AS text) FROM {table} x WHERE tenant_id = :t", t=tenant_id)]
    return "\n".join(rows)


@requires_pg
def test_preview_lists_secrets_and_addresses_and_never_answers_a_secret_value(world, tenants):  # noqa: F811
    tenant_id, headers = tenants[0]
    with world.rest() as c:
        got = c.post(f"{BASE}/preview", json={"content": source()}, headers=headers)
    body = got.json()
    assert FIRST not in got.text and SECOND not in got.text
    assert [(s["node"], s["field"], s["name"]) for s in body["secrets"]] == [
        ("Get", "header X-Api-Key", "get_x_api_key"), ("Send", "header X-Token", "send_x_token")]
    assert all("value" not in s for s in body["secrets"])
    assert body["can_store_secrets"] and body["session_id"] and body["session_expires_at"]
    (email,) = body["emails"]
    assert (email["input"], email["node"], email["address"]) == ("notify_to", "Send", ADDRESS)
    assert ADDRESS not in json.dumps([body["report"], body["workflows"]])
    (sealed,) = world.sql(f"SELECT CAST(x AS text), ciphertext FROM {SESSIONS} x WHERE tenant_id = :t", t=tenant_id)
    assert FIRST not in sealed[0] and FIRST.encode() not in bytes(sealed[1])
    assert ADDRESS not in sealed[0] and count(world, tenant_id, "tenant_secrets") == 0


@requires_pg
def test_create_stores_only_the_ticked_secrets_and_leaves_the_rest_as_placeholders(world, tenants, caplog):  # noqa: F811
    tenant_id, headers = tenants[0]
    caplog.set_level(logging.DEBUG)
    with world.rest() as c:
        found = preview(c, headers)
        made = create(c, headers, found, [pick(found, 0, "crm.key")])
        assert made.status_code == 201, made.text
        body = made.json()
        workflow = c.get(f"/workflows/{body['workflows'][0]['workflow_id']}", headers=headers).json()
        listed = c.get("/secrets", headers=headers).json()
        record = c.get(f"{BASE}/{body['id']}", headers=headers).json()
    assert [s["name"] for s in listed] == ["crm.key"] and value_of(world, tenant_id, "crm.key") == FIRST
    steps = workflow["draft_spec"]["steps"]
    assert steps[0]["input"]["headers"]["X-Api-Key"] == "secret:crm.key"
    placeholder = found["secrets"][1]["key"]
    assert steps[1]["input"]["headers"]["X-Token"] == placeholder
    assert [r["reference"] for r in body["report"]["required_secrets"]] == [placeholder]
    assert [r["reference"] for r in body["report"]["bound_secrets"]] == ["secret:crm.key"]
    assert body["secrets"] == {"stored": ["crm.key"], "reused": []}
    assert count(world, tenant_id, SESSIONS) == 0, "the session is consumed"
    assert record["report"] == body["report"]
    for text in (made.text, json.dumps(record), everything_stored(world, tenant_id), caplog.text):
        assert FIRST not in text and SECOND not in text


@requires_pg
def test_an_address_becomes_an_input_and_is_kept_only_as_a_chosen_default(world, tenants, caplog):  # noqa: F811
    tenant_id, headers = tenants[0]
    caplog.set_level(logging.DEBUG)
    with world.rest() as c:
        found = preview(c, headers)
        plain = create(c, headers, found).json()
        workflow = c.get(f"/workflows/{plain['workflows'][0]['workflow_id']}", headers=headers).json()
    schema = workflow["draft_spec"]["input_schema"]
    assert schema["required"] == ["notify_to"] and "default" not in schema["properties"]["notify_to"]
    assert workflow["draft_spec"]["steps"][1]["input"]["json"] == {"notify_to": {"$ref": "input.notify_to"}}
    (listed,) = plain["report"]["email_inputs"]
    assert listed["input"] == "notify_to" and listed["has_default"] is False
    assert ADDRESS not in json.dumps(plain) and ADDRESS not in everything_stored(world, tenant_id)
    with world.rest() as c:
        found = preview(c, headers)
        chosen = create(c, headers, found, email_defaults=[found["emails"][0]["key"]]).json()
        workflow = c.get(f"/workflows/{chosen['workflows'][0]['workflow_id']}", headers=headers).json()
        record = c.get(f"{BASE}/{chosen['id']}", headers=headers).json()
    field = workflow["draft_spec"]["input_schema"]["properties"]["notify_to"]
    assert field["default"] == ADDRESS and field["x-eap-apply-default"] is True
    assert chosen["report"]["email_inputs"][0]["has_default"] is True
    assert ADDRESS not in json.dumps([chosen, record]) and ADDRESS not in caplog.text
    others = [r[0] for table in ("workflow_imports", "audit_log")
              for r in world.sql(f"SELECT CAST(x AS text) FROM {table} x WHERE tenant_id = :t", t=tenant_id)]
    assert ADDRESS not in "\n".join(others)


@requires_pg
def test_a_stored_secret_is_tagged_with_its_import_and_a_reused_one_keeps_its_tags(world, tenants):  # noqa: F811
    (tenant_id, headers), (_, other_headers) = tenants
    kept = {"value": "FAKE-existing-value", "tags": ["env:prod"]}
    with world.rest() as c:
        assert c.put("/secrets/crm.key", json={"value": "FAKE-other-tenant"}, headers=other_headers).status_code == 200
        assert c.put("/secrets/kept.key", json=kept, headers=headers).status_code == 200
        found = preview(c, headers)
        made = create(c, headers, found, [pick(found, 0, "crm.key"), pick(found, 1, "kept.key", reuse=True)])
        assert made.status_code == 201, made.text
        tags = sorted([f"import:{made.json()['id']}", "source:import", "source:n8n"])
        listed = {s["name"]: s["tags"] for s in c.get("/secrets", headers=headers).json()}
        by_tag = c.get("/secrets", params={"tag": f"import:{made.json()['id']}"}, headers=headers).json()
        (other,) = c.get("/secrets", headers=other_headers).json()
    assert listed == {"crm.key": tags, "kept.key": ["env:prod"]}
    assert [s["name"] for s in by_tag] == ["crm.key"] and other["tags"] == []
    audited = world.sql(
        "SELECT detail FROM audit_log WHERE tenant_id = :t AND action = 'secret.tags_change'"
        " AND resource_id = 'crm.key'", t=tenant_id)
    assert [r[0] for r in audited] == [{"name": "crm.key", "added": " ".join(tags)}]


@requires_pg
def test_a_taken_name_is_refused_unless_reused_and_a_reused_value_is_not_changed(world, tenants):  # noqa: F811
    tenant_id, headers = tenants[0]
    with world.rest() as c:
        assert c.put("/secrets/crm.key", json={"value": "FAKE-existing-value"}, headers=headers).status_code == 200
        found = preview(c, headers)
        refused = create(c, headers, found, [pick(found, 1, "other.key"), pick(found, 0, "crm.key")])
        assert refused.status_code == 409 and refused.json()["code"] == "secret_name_taken", refused.text
        assert FIRST not in refused.text
        assert [count(world, tenant_id, t) for t in TABLES] == [0, 0, 0, 1, 1], "nothing written, session kept"
        made = create(c, headers, found, [pick(found, 0, "crm.key", reuse=True)])
    assert made.status_code == 201, made.text
    assert made.json()["secrets"] == {"stored": [], "reused": ["crm.key"]}
    assert value_of(world, tenant_id, "crm.key") == "FAKE-existing-value"
    assert count(world, tenant_id, SESSIONS) == 0


@requires_pg
def test_a_name_taken_while_the_import_is_written_leaves_nothing(world, tenants, monkeypatch):  # noqa: F811
    from eap_api.services.secrets import SecretService

    tenant_id, headers = tenants[0]
    with world.rest() as c:
        found = preview(c, headers)
        assert c.put("/secrets/late.key", json={"value": "FAKE-existing-value"}, headers=headers).status_code == 200
        monkeypatch.setattr(SecretService, "check_new", lambda *_: None)  # the check passed before the other write
        refused = create(c, headers, found, [pick(found, 0, "late.key")])
    assert refused.status_code == 409 and refused.json()["code"] == "secret_name_taken", refused.text
    assert [count(world, tenant_id, t) for t in TABLES] == [0, 0, 0, 1, 1]
    assert value_of(world, tenant_id, "late.key") == "FAKE-existing-value"


@requires_pg
def test_a_typed_value_replaces_the_files(world, tenants):  # noqa: F811
    tenant_id, headers = tenants[0]
    with world.rest() as c:
        made = create(c, headers, {}, [{"key": preview(c, headers)["secrets"][0]["key"], "name": "typed.key",
                                        "value": "FAKE-typed-value"}])
    assert made.status_code == 201, made.text
    assert value_of(world, tenant_id, "typed.key") == "FAKE-typed-value" and "FAKE-typed-value" not in made.text


@requires_pg
def test_one_name_for_the_same_value_is_stored_once_and_not_for_two_values(world, tenants):  # noqa: F811
    tenant_id, headers = tenants[0]
    with world.rest() as c:
        found = preview(c, headers)
        refused = create(c, headers, found, [pick(found, 0, "one.key"), pick(found, 1, "one.key")])
    assert refused.status_code == 422 and refused.json()["code"] == "duplicate_secret_name", refused.text
    assert count(world, tenant_id, "workflows") == 0


@requires_pg
@pytest.mark.parametrize("change, status, code", [
    ({"secrets": [{"key": "secret:import-00000000-1", "name": "a.key"}]}, 422, "unknown_secret_item"),
    ({"email_defaults": ["email-9"]}, 422, "unknown_email_item"),
    ({"name": "Bad Name"}, 422, "secret_name_invalid"),
    ({"name": FIRST.lower()}, 422, "secret_name_holds_value"),
    ({"session_id": "no-such-session", "name": "a.key"}, 422, "import_session_expired"),
    ({"session_id": None, "name": "a.key"}, 422, "import_session_expired"),
    ({"content": source().replace("Secret import", "Another file"), "name": "a.key"}, 422, None),
], ids=["unknown-secret", "unknown-email", "bad-name", "value-as-name", "no-session", "without-session", "other-file"])
def test_a_refused_choice_says_why_and_writes_nothing(world, tenants, change, status, code):  # noqa: F811
    tenant_id, headers = tenants[0]
    with world.rest() as c:
        found = preview(c, headers)
        change = dict(change)
        name = change.pop("name", None)
        secrets = change.pop("secrets", [pick(found, 0, name)] if name else [])
        refused = create(c, headers, found, secrets, **change)
    assert refused.status_code == status, refused.text
    if code:
        assert refused.json()["code"] == code
    assert FIRST not in refused.text and FIRST.lower() not in refused.text
    assert [count(world, tenant_id, t) for t in TABLES] == [0, 0, 0, 0, 1]


@requires_pg
def test_a_malformed_choice_never_echoes_the_typed_value(world, tenants, caplog):  # noqa: F811
    _, headers = tenants[0]
    caplog.set_level(logging.DEBUG)
    with world.rest() as c:
        refused = c.post(BASE, headers=headers, json={"content": source(), "attest": True, "secrets": [
            {"key": "k", "name": "a", "value": "CANARY-typed-9999" * 600}]})
        extra = c.post(BASE, headers=headers, json={"content": source(), "attest": True, "secrets": [
            {"key": "k", "name": "a", "values": "CANARY-typed-9999"}]})
    assert refused.status_code == 422 and extra.status_code == 422
    assert "CANARY-typed-9999" not in refused.text + extra.text + caplog.text


@requires_pg
def test_an_expired_session_is_unusable_and_cleaned(world, tenants):  # noqa: F811
    from eap_api.service_deps.workflow_imports import build_import_sessions

    tenant_id, headers = tenants[0]
    with world.rest() as c:
        found = preview(c, headers)
        world.sql(f"UPDATE {SESSIONS} SET expires_at = now() - interval '1 second' WHERE tenant_id = :t", t=tenant_id)
        refused = create(c, headers, found, [pick(found, 0, "a.key")])
        assert refused.status_code == 422 and refused.json()["code"] == "import_session_expired", refused.text
        assert count(world, tenant_id, "tenant_secrets") == 0
        build_import_sessions(world.app.state.database_engine).purge_expired()
        assert count(world, tenant_id, SESSIONS) == 0


@requires_pg
def test_the_api_maintenance_round_cleans_expired_sessions(world, tenants, monkeypatch):  # noqa: F811
    import eap_api.app as app_module

    tenant_id, headers = tenants[0]
    with world.rest() as c:
        preview(c, headers)
    world.sql(f"UPDATE {SESSIONS} SET expires_at = now() - interval '1 second' WHERE tenant_id = :t", t=tenant_id)
    asyncio.run(app_module._purge_import_sessions(world.app))
    assert count(world, tenant_id, SESSIONS) == 0


@requires_pg
def test_reading_a_file_again_replaces_the_persons_session(world, tenants):  # noqa: F811
    tenant_id, headers = tenants[0]
    with world.rest() as c:
        first, second = preview(c, headers), preview(c, headers)
        stale = create(c, headers, first, [pick(first, 0, "a.key")])
    assert first["session_id"] != second["session_id"] and count(world, tenant_id, SESSIONS) == 1
    assert stale.status_code == 422 and stale.json()["code"] == "import_session_expired"


@requires_pg
def test_a_session_serves_only_the_person_and_tenant_that_read_the_file(world, tenants):  # noqa: F811
    from .conftest import get_auth_header

    (tenant_id, headers), (_, other) = tenants
    with world.rest() as c:
        found = preview(c, headers)
        for stranger in (other, get_auth_header(tenant_id, "mallory")):
            refused = create(c, stranger, found, [pick(found, 0, "a.key")])
            assert refused.status_code == 422 and refused.json()["code"] == "import_session_expired", refused.text
    assert count(world, tenant_id, "tenant_secrets") == 0


@requires_pg
def test_without_the_platform_key_nothing_is_kept_and_preview_still_works(world, tenants, monkeypatch):  # noqa: F811
    from eap_secrets import KEY_ENV

    tenant_id, headers = tenants[0]
    monkeypatch.delenv(KEY_ENV)
    with world.rest() as c:
        found = preview(c, headers)
        assert found["can_store_secrets"] is False and found["session_id"] is None and len(found["secrets"]) == 2
        assert create(c, headers, found).status_code == 201
    assert count(world, tenant_id, SESSIONS) == 0


@requires_pg
def test_a_key_over_mcp_sees_no_values_or_addresses_keeps_no_session_and_cannot_store(world, tenants):  # noqa: F811
    tenant_id, headers = tenants[0]
    manager = world.make_key(headers, scopes=["agui:run", "manage"])
    got = world.call(manager, "workflow.import.preview", {"content": source()})
    assert not got.is_error, got.data
    text = json.dumps(got.data)
    assert FIRST not in text and ADDRESS not in text and got.data.get("session_id") is None
    assert got.data["secrets"] == [] and count(world, tenant_id, SESSIONS) == 0

    async def tool_parameters() -> set[str]:
        async with world.session(manager) as client:
            (tool,) = [t for t in await client.list_tools() if t.name == "workflow.import"]
            return set(tool.inputSchema["properties"])

    # The tool takes no secret choice at all.
    assert not {"secrets", "session_id"} & asyncio.run(tool_parameters())


@requires_pg
def test_only_a_person_may_store_through_the_service(world, tenants):  # noqa: F811
    """Whatever entry point calls it: the service refuses a principal that is not a person."""
    from types import SimpleNamespace

    from eap_api.services.errors import Forbidden
    from eap_api.services.workflow_imports import WorkflowImportService
    from eap_api.workflows.import_schemas import SecretChoice

    principal = SimpleNamespace(kind="api_key", agent_ids=None, workflow_ids=None, subject="k", extra={})
    access = SimpleNamespace(principal=principal, require=lambda *_: None)
    service = WorkflowImportService(None, None, access, secrets=object(), sessions=object())
    with pytest.raises(Forbidden) as refused:
        service.create("t", "k", source(), None, None, None, secrets=[SecretChoice(key="k", name="a")])
    assert refused.value.code == "not_a_person"


@requires_pg
def test_a_person_who_may_not_create_secrets_is_offered_none_to_store(_wave1_world, monkeypatch, secrets_key):  # noqa: F811
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:echo")
    w = _wave1_world
    w.use(w.engine)
    url = f"/api/v1{BASE}"
    found = w.client.post(f"{url}/preview", json={"content": source()}, headers=w.h("eve"))
    assert found.status_code == 200, found.text
    body = found.json()
    assert body["can_store_secrets"] is False and body["session_id"] is None
    refused = w.client.post(url, headers=w.h("eve"), json={"content": source(), "attest": True, "secrets": [
        {"key": body["secrets"][0]["key"], "name": "a.key", "value": "FAKE-typed-value"}]})
    assert refused.status_code == 403, refused.text
    assert w.count("tenant_secrets") == 0 and w.count("workflows") == 0
    with w.app.state.database_engine.begin() as conn:
        from sqlalchemy import text

        conn.execute(text("DELETE FROM workflow_import_sessions WHERE tenant_id = :t"), {"t": w.tenant})
