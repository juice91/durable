"""The built-in workflow templates over the API (docs/workflows/templates.md): listing, one template, and using one,
which makes drafts and an eval suite and nothing else."""

from __future__ import annotations

import jsonschema
import pytest
from sqlalchemy import text

from eap_api.services.webhook_ingest import apply_input_map, payload_errors
from eap_api.services.workflow_templates import default_templates_directory
from eap_schemas.workflow_templates import load_templates

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401 - the viewer's world

BASE = "/workflow-templates"
IDS = {
    "api-health-check", "batch-summarise", "draft-judge-revise", "feed-digest", "github-event-triage",
    "inbound-lead-enrichment", "metrics-report", "page-change-monitor",
}


def test_the_packaged_templates_are_the_ones_the_api_reads():
    assert {t.id for t in load_templates(default_templates_directory())} == IDS


@pytest.mark.parametrize("template", [t for t in load_templates(default_templates_directory()) if t.triggers],
                         ids=lambda t: t.id)
def test_a_suggested_trigger_gives_an_input_the_workflow_takes(template):
    schema = template.workflow.input_schema
    for trigger in template.triggers:
        if trigger.kind == "schedule":
            jsonschema.validate(trigger.input, schema)
            continue
        assert payload_errors(trigger.payload_schema, trigger.sample_payload) == []
        mapped = apply_input_map(trigger.input_map, trigger.sample_payload)
        jsonschema.validate(mapped, schema)
        assert mapped["dry"] is False


@pytest.fixture
def tenant(world, secrets_key, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:echo,test:structured")
    tenant_id, headers = world.tenant_of()
    yield tenant_id, headers
    for table in ("eval_cases", "eval_suites", "agent_versions", "agents", "workflow_versions", "workflows",
                  "audit_log"):
        world.sql(f"DELETE FROM {table} WHERE tenant_id = :t", t=tenant_id)


def rows(world, tenant_id: str, table: str) -> int:  # noqa: F811
    return world.sql(f"SELECT count(*) FROM {table} WHERE tenant_id = :t", t=tenant_id)[0][0]


@requires_pg
def test_the_list_says_what_each_template_needs(world, tenant):  # noqa: F811
    _, headers = tenant
    with world.rest() as c:
        body = c.get(BASE, headers=headers).json()
        assert c.get(BASE).status_code == 401
    items = {item["id"]: item for item in body["items"]}
    assert set(items) == IDS and all(item["available"] and item["missing"] == [] for item in items.values())
    digest = items["feed-digest"]
    assert digest["title"] and digest["summary"] and digest["shows"] and digest["wave"] == 1
    assert [s["name"] for s in digest["secrets"]] == ["digest-webhook-token"]
    assert digest["tools"] == ["http.request", "workflow.return"]


@requires_pg
def test_one_template_shows_its_definition_and_an_unknown_one_is_404(world, tenant):  # noqa: F811
    _, headers = tenant
    with world.rest() as c:
        got = c.get(f"{BASE}/github-event-triage", headers=headers).json()
        missing = c.get(f"{BASE}/nope", headers=headers)
        traversal = c.get(f"{BASE}/..%2F..%2Fsecrets", headers=headers)
    assert got["setup"] and got["triggers"][0]["kind"] == "webhook" and got["sample_input"]["dry"] is True
    assert got["agents"][0]["id"] == "issue-classifier" and got["workflow"]["steps"]
    assert missing.status_code == 404 and missing.json()["code"] == "template_not_found"
    assert traversal.status_code == 404


@requires_pg
def test_using_a_template_makes_drafts_and_an_eval_suite_and_nothing_else(world, tenant):  # noqa: F811
    tenant_id, headers = tenant
    with world.rest() as c:
        used = c.post(f"{BASE}/draft-judge-revise/use", json={"model": "test:echo"}, headers=headers)
        assert used.status_code == 201, used.text
        body = used.json()
        workflow = c.get(f"/workflows/{body['workflow_id']}", headers=headers).json()
        suites = c.get(f"/workflows/{body['workflow_id']}/evals/suites", headers=headers).json()
        suite = c.get(f"/eval-suites/{body['eval_suite_id']}", headers=headers).json()
        agent = c.get(f"/agents/{body['agents'][0]['agent_id']}", headers=headers).json()
    assert workflow["latest_version"] is None and workflow["draft_spec"]["name"] == "Draft, judge and revise"
    assert agent["draft_spec"]["model"] == {"provider": "test", "name": "echo"}
    assert [a["template_id"] for a in body["agents"]] == ["drafter", "draft-judge"]
    assert body["eval_suite_id"] in str(suites) and [case["name"] for case in suite["cases"]] == ["a draft comes out"]
    for table in ("agent_versions", "workflow_versions", "workflow_schedules", "webhook_triggers", "tenant_secrets"):
        assert rows(world, tenant_id, table) == 0, table


@requires_pg
def test_using_a_template_twice_never_overwrites(world, tenant):  # noqa: F811
    tenant_id, headers = tenant
    with world.rest() as c:
        first = c.post(f"{BASE}/batch-summarise/use", json={"model": "test:echo"}, headers=headers).json()
        second = c.post(f"{BASE}/batch-summarise/use", json={"model": "test:echo"}, headers=headers).json()
    assert first["workflow_id"] != second["workflow_id"] and first["slug"] != second["slug"]
    assert first["agents"][0]["id"] != second["agents"][0]["id"]
    assert rows(world, tenant_id, "workflows") == 2 and rows(world, tenant_id, "agents") == 2
    with world.rest() as c:  # the second workflow runs the second agent
        spec = c.get(f"/workflows/{second['workflow_id']}", headers=headers).json()["draft_spec"]
    assert spec["steps"][0]["body"]["steps"][0]["agent_id"] == second["agents"][0]["agent_id"]


@requires_pg
def test_a_template_whose_tool_is_off_says_so_and_writes_nothing(world, tenant, monkeypatch):  # noqa: F811
    tenant_id, headers = tenant
    monkeypatch.setenv("EAP_ALLOWED_TOOLS", "workflow.return")
    with world.rest() as c:
        listed = {i["id"]: i for i in c.get(BASE, headers=headers).json()["items"]}
        refused = c.post(f"{BASE}/feed-digest/use", json={"model": "test:echo"}, headers=headers)
    assert listed["feed-digest"]["available"] is False and listed["feed-digest"]["missing"] == ["tool:http.request"]
    assert listed["batch-summarise"]["available"] is True
    assert refused.status_code == 409 and refused.json()["code"] == "template_unavailable"
    assert rows(world, tenant_id, "agents") == 0 and rows(world, tenant_id, "workflows") == 0


@requires_pg
def test_a_model_the_platform_does_not_allow_writes_nothing(world, tenant):  # noqa: F811
    tenant_id, headers = tenant
    with world.rest() as c:
        refused = c.post(f"{BASE}/feed-digest/use", json={"model": "nowhere:model"}, headers=headers)
        unknown = c.post(f"{BASE}/nope/use", json={}, headers=headers)
        extra = c.post(f"{BASE}/feed-digest/use", json={"publish": True}, headers=headers)
    assert refused.status_code == 422 and refused.json()["code"] == "model_not_allowed"
    assert unknown.status_code == 404 and extra.status_code == 422
    assert rows(world, tenant_id, "agents") == 0 and rows(world, tenant_id, "workflows") == 0


@requires_pg
def test_a_template_that_fails_part_way_leaves_nothing(world, tenant, monkeypatch):  # noqa: F811
    from eap_run_store.evals import EvalStore

    tenant_id, headers = tenant

    def fail(*_args, **_kwargs):
        raise RuntimeError("injected")

    monkeypatch.setattr(EvalStore, "add_case", fail)  # the last thing a use writes
    with world.rest() as c:
        failed = c.post(f"{BASE}/draft-judge-revise/use", json={"model": "test:echo"}, headers=headers)
    assert failed.status_code == 500
    for table in ("agents", "workflows", "eval_suites", "eval_cases"):
        assert rows(world, tenant_id, table) == 0, table


@requires_pg
def test_a_viewer_may_read_the_templates_and_not_use_one(_wave1_world, monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:echo")
    w = _wave1_world
    w.use(w.engine)
    assert w.client.get(f"/api/v1{BASE}", headers=w.h("vic")).status_code == 200
    refused = w.client.post(f"/api/v1{BASE}/batch-summarise/use", json={}, headers=w.h("vic"))
    assert refused.status_code == 403, refused.text
    with w.app.state.database_engine.connect() as conn:
        found = conn.execute(text("SELECT count(*) FROM workflows WHERE tenant_id = :t"), {"t": w.tenant}).scalar_one()
    assert found == 0
