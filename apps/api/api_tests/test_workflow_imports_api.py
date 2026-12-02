"""Importing a workflow file (docs/workflows/import.md): preview writes nothing, create makes drafts and one record, in
one transaction, for people with `create` and keys with `manage` only, inside the caller's tenant."""

from __future__ import annotations

import hashlib
import json

import pytest
from sqlalchemy import text

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401 - the viewer's world

BASE = "/workflow-imports"
CANARY = "CANARY-not-kept-4471"
TABLES = ("workflow_imports", "agents", "workflows")
NEVER = ("agent_versions", "workflow_versions", "workflow_schedules", "webhook_triggers", "tenant_secrets",
         "knowledge_bases", "mcp_servers", "runs")


def _node(name: str, kind: str, parameters: dict | None = None) -> dict:
    return {"id": name, "name": name, "type": kind, "typeVersion": 1, "position": [0, 0],
            "parameters": parameters or {}}


def source(name: str = "Synthetic import") -> str:
    """A synthetic n8n file: a schedule, a request with a key, an agent, one node without an equivalent and a note."""
    nodes = [
        _node("Timer", "n8n-nodes-base.scheduleTrigger",
              {"rule": {"interval": [{"field": "cronExpression", "expression": "0 7 * * *"}]}}),
        _node("Get", "n8n-nodes-base.httpRequest", {
            "url": "https://api.example.com/items", "sendHeaders": True,
            "headerParameters": {"parameters": [{"name": "X-Api-Key", "value": "FAKE-key-value-2208"}]}}),
        _node("Think", "@n8n/n8n-nodes-langchain.agent",
              {"promptType": "define", "text": "Summarise", "options": {"systemMessage": "Be brief."}}),
        _node("Code", "n8n-nodes-base.code", {"jsCode": "return 1"}),
        _node("Note", "n8n-nodes-base.stickyNote", {"content": CANARY}),
    ]
    links = {a: {"main": [[{"node": b, "type": "main", "index": 0}]]}
             for a, b in (("Timer", "Get"), ("Get", "Think"), ("Think", "Code"))}
    return json.dumps({"name": name, "nodes": nodes, "connections": links, "pinData": {"Get": [{"json": CANARY}]}})


@pytest.fixture
def tenants(world, secrets_key, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:echo")
    made = [world.tenant_of(), world.tenant_of()]
    yield made
    for tenant_id, _ in made:
        for table in ("workflow_imports", "workflow_import_drafts", "agent_versions", "agents", "workflow_versions",
                      "workflows", "audit_log", "api_keys"):
            world.sql(f"DELETE FROM {table} WHERE tenant_id = :t", t=tenant_id)


def rows(world, tenant_id: str, table: str) -> int:  # noqa: F811
    return world.sql(f"SELECT count(*) FROM {table} WHERE tenant_id = :t", t=tenant_id)[0][0]


def nothing_written(world, tenant_id: str) -> bool:  # noqa: F811
    return all(rows(world, tenant_id, table) == 0 for table in (*TABLES, *NEVER))


def create(client, headers, content: str | None = None, **body):
    body = {"content": content or source(), "attest": True, **body}
    return client.post(BASE, json=body, headers=headers)


@requires_pg
def test_preview_answers_drafts_and_a_report_and_writes_nothing(world, tenants):  # noqa: F811
    tenant_id, headers = tenants[0]
    with world.rest() as c:
        got = c.post(f"{BASE}/preview", json={"content": source(), "file_name": "flow.json"}, headers=headers)
        unauthenticated = c.post(f"{BASE}/preview", json={"content": source()})
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["source"]["format"] == "n8n" and body["source"]["file_name"] == "flow.json"
    assert [w["name"] for w in body["workflows"]] == ["Synthetic import"] and len(body["agents"]) == 1
    assert body["report"]["outcome"] == "partial" and [i["code"] for i in body["report"]["open_items"]] == ["code_node"]
    assert any("0 7 * * *" in line for line in body["suggested"])
    assert "FAKE-key-value-2208" not in got.text and CANARY not in got.text
    assert unauthenticated.status_code == 401 and nothing_written(world, tenant_id)


@requires_pg
def test_create_makes_drafts_one_record_and_an_audit_row(world, tenants):  # noqa: F811
    tenant_id, headers = tenants[0]
    content = source()
    with world.rest() as c:
        made = create(c, headers, content, source="https://example.com/flows/one.json", file_name="one.json")
        assert made.status_code == 201, made.text
        body = made.json()
        workflow = c.get(f"/workflows/{body['workflows'][0]['workflow_id']}", headers=headers).json()
        agent = c.get(f"/agents/{body['agents'][0]['agent_id']}", headers=headers).json()
        listed = c.get(BASE, headers=headers).json()
        one = c.get(f"{BASE}/{body['id']}", headers=headers).json()
    assert workflow["latest_version"] is None and agent["draft_spec"]["instructions"] == "Be brief."
    steps = workflow["draft_spec"]["steps"]
    assert [s.get("tool_id") for s in steps if s.get("tool_id") == "import.todo"] == ["import.todo"]
    assert any(s.get("agent_id") == body["agents"][0]["agent_id"] for s in steps)
    assert body["agents"][0]["source_id"] == body["report"]["review"][0]
    for table in NEVER:
        assert rows(world, tenant_id, table) == 0, table
    digest = hashlib.sha256(content.encode()).hexdigest()
    assert [i["id"] for i in listed["items"]] == [body["id"]] and "report" not in listed["items"][0]
    assert one["sha256"] == digest and one["format"] == "n8n" and one["file_name"] == "one.json"
    assert one["source_url"] == "https://example.com/flows/one.json" and one["attested_by"] == "alice"
    assert one["workflow_ids"] == [body["workflows"][0]["workflow_id"]]
    assert one["agent_ids"] == [body["agents"][0]["agent_id"]] and one["report"] == body["report"]
    audit = world.sql(
        "SELECT actor_subject, resource_kind, resource_id, detail FROM audit_log "
        "WHERE tenant_id = :t AND action = 'workflow.import'", t=tenant_id)
    assert [(a[0], a[1], a[2]) for a in audit] == [("alice", "workflow_import", body["id"])]
    assert audit[0][3]["sha256"] == digest and audit[0][3]["format"] == "n8n"
    assert (audit[0][3]["workflows"], audit[0][3]["agents"]) == (1, 1)
    stored = world.sql("SELECT CAST(w AS text) FROM workflow_imports w WHERE tenant_id = :t", t=tenant_id)[0][0]
    assert CANARY not in stored and "FAKE-key-value-2208" not in stored and "api.example.com/items" not in stored
    # The draft as written is kept apart from the record, for comparison: never the file's secrets or pinned data.
    kept = world.sql("SELECT CAST(d AS text) FROM workflow_import_drafts d WHERE tenant_id = :t", t=tenant_id)
    assert len(kept) == 1 and CANARY not in kept[0][0] and "FAKE-key-value-2208" not in kept[0][0]


@requires_pg
def test_importing_twice_never_overwrites_and_suffixes_the_names(world, tenants):  # noqa: F811
    tenant_id, headers = tenants[0]
    with world.rest() as c:
        first, second = create(c, headers).json(), create(c, headers).json()
    assert first["workflows"][0]["workflow_id"] != second["workflows"][0]["workflow_id"]
    assert [first["workflows"][0]["name"], second["workflows"][0]["name"]] == [
        "Synthetic import", "Synthetic import (2)"]
    assert first["agents"][0]["name"] != second["agents"][0]["name"]
    assert first["workflows"][0]["slug"] != second["workflows"][0]["slug"]
    assert [rows(world, tenant_id, t) for t in TABLES] == [2, 2, 2]


@requires_pg
@pytest.mark.parametrize("body, code", [
    ({"content": "{", "attest": True}, "parse_failed"),
    ({"content": f"just: {CANARY}", "attest": True}, "unknown_format"),
    ({"content": "x" * (2 * 1024 * 1024 + 1), "attest": True}, "too_large"),
    ({"content": source(), "format": "dify", "attest": True}, "not_a_workflow"),
    ({"content": source(), "source": "https://user:pw@example.com/x", "attest": True}, "source_not_allowed"),
    ({"content": source(), "source": "https://example.com/x?token=sk-" + "a" * 30, "attest": True},
     "source_not_allowed"),
    ({"content": source(), "source": "file:///etc/hosts", "attest": True}, "source_not_allowed"),
    ({"content": source()}, None),
    ({"content": source(), "attest": False}, None),
    ({"content": source(), "attest": True, "publish": True}, None),
], ids=["broken", "unknown", "too-large", "wrong-format", "userinfo", "token", "not-http", "no-attest",
        "false-attest", "extra-field"])
def test_a_refused_import_says_why_without_the_file_and_writes_nothing(world, tenants, body, code):  # noqa: F811
    tenant_id, headers = tenants[0]
    with world.rest() as c:
        refused = c.post(BASE, json=body, headers=headers)
    assert refused.status_code == 422, refused.text
    if code:
        assert refused.json()["code"] == code
    assert CANARY not in refused.text and nothing_written(world, tenant_id)


@requires_pg
def test_another_tenant_sees_nothing_of_an_import(world, tenants):  # noqa: F811
    (_, headers), (other_id, other) = tenants
    with world.rest() as c:
        made = create(c, headers).json()
        assert c.get(BASE, headers=other).json()["items"] == []
        assert c.get(f"{BASE}/{made['id']}", headers=other).status_code == 404
        assert c.get(f"/workflows/{made['workflows'][0]['workflow_id']}", headers=other).status_code == 404
    assert nothing_written(world, other_id)


@requires_pg
@pytest.mark.parametrize("where", ["record", "audit", "second workflow"])
def test_a_failure_leaves_nothing_behind(world, tenants, monkeypatch, where):  # noqa: F811
    import eap_api.services.architect as architect_service
    import eap_api.services.workflow_imports as service

    tenant_id, headers = tenants[0]

    def fail(*_args, **_kwargs):
        raise RuntimeError("injected")

    content = source()
    if where == "record":
        monkeypatch.setattr(service, "add_import", fail)
    elif where == "audit":
        monkeypatch.setattr(service, "add_audit", fail)
    else:  # two triggers: two workflows; the second one's compile fails after the first one's insert
        document = json.loads(content)
        document["nodes"].append(_node("Hand", "n8n-nodes-base.manualTrigger"))
        document["nodes"].append(_node("Other", "n8n-nodes-base.httpRequest", {"url": "https://example.com/"}))
        document["connections"]["Hand"] = {"main": [[{"node": "Other", "type": "main", "index": 0}]]}
        content = json.dumps(document)
        real, calls = architect_service.compile_workflow, []

        def second_fails(spec, allowlist):
            calls.append(spec)
            if len(calls) == 2:
                raise RuntimeError("injected")
            return real(spec, allowlist)

        monkeypatch.setattr(architect_service, "compile_workflow", second_fails)
    with world.rest() as c:
        failed = create(c, headers, content)
    assert failed.status_code == 500, failed.text
    assert nothing_written(world, tenant_id)
    assert world.sql("SELECT count(*) FROM audit_log WHERE tenant_id = :t AND action = 'workflow.import'",
                     t=tenant_id)[0][0] == 0


@requires_pg
def test_conversions_are_limited_in_number(world, tenants):  # noqa: F811
    from eap_api.services import workflow_imports as service

    tenant_id, headers = tenants[0]
    taken = [service.CONVERSIONS.acquire(blocking=False) for _ in range(service.MAX_CONVERSIONS)]
    try:
        with world.rest() as c:
            busy = c.post(f"{BASE}/preview", json={"content": source()}, headers=headers)
    finally:
        for _ in taken:
            service.CONVERSIONS.release()
    assert all(taken) and busy.status_code == 429 and busy.json()["code"] == "import_busy"
    assert busy.headers["retry-after"]


@requires_pg
def test_over_mcp_preview_reads_and_import_needs_an_unrestricted_manage_key(world, tenants):  # noqa: F811
    tenant_id, headers = tenants[0]
    reader = world.make_key(headers)
    manager = world.make_key(headers, scopes=["agui:run", "manage"])
    agent_id = world.publish_agent(headers)
    limited = world.make_key(headers, scopes=["agui:run", "manage"], agent_ids=[agent_id])
    arguments = {"content": source(), "attest": True}
    preview = world.call(reader, "workflow.import.preview", {"content": source()})
    assert not preview.is_error and preview.data["report"]["outcome"] == "partial", preview.data
    assert world.call(reader, "workflow.import", arguments).error["code"] == "scope_required"
    assert world.call(limited, "workflow.import", arguments).error["code"] == "forbidden"
    assert world.call(manager, "workflow.import", {"content": source(), "attest": False}).is_error
    assert rows(world, tenant_id, "workflow_imports") == 0 and rows(world, tenant_id, "workflows") == 0
    made = world.call(manager, "workflow.import", arguments)
    assert not made.is_error, made.data
    assert rows(world, tenant_id, "workflow_imports") == 1 and rows(world, tenant_id, "workflow_versions") == 0
    actor = world.sql("SELECT actor_kind FROM audit_log WHERE tenant_id = :t AND action = 'workflow.import'",
                      t=tenant_id)
    assert [a[0] for a in actor] == ["api_key"]
    refused = world.call(manager, "workflow.import", {"content": f"just: {CANARY}", "attest": True})
    assert refused.error["code"] == "unknown_format" and CANARY not in json.dumps(refused.data)


@requires_pg
def test_a_viewer_cannot_import(_wave1_world, monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:echo")
    w = _wave1_world
    w.use(w.engine)

    def counts() -> list[int]:
        with w.app.state.database_engine.connect() as conn:
            return [conn.execute(text(f"SELECT count(*) FROM {t} WHERE tenant_id = :t"), {"t": w.tenant}).scalar_one()
                    for t in TABLES]

    before = counts()
    refused = w.client.post(f"/api/v1{BASE}", json={"content": source(), "attest": True}, headers=w.h("vic"))
    assert refused.status_code == 403, refused.text
    assert counts() == before
