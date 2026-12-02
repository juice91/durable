"""The shipping rules of the built-in workflow templates (docs/workflows/templates.md): ours and licence-clean, each
compiles and passes the publish checks that need no database, uses only available capabilities, keeps every side effect
behind an approval or the dry-run switch, never sends a secret to an address a run chooses, and has an eval suite.

That each publishes on a clean tenant and passes its eval suite with scripted models is checked end to end by
apps/worker/worker_tests/test_workflow_templates_e2e.py. No database here."""

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import jsonschema
import pytest

from eap_run_store.workflow_checks import loop_limit_problems, step_id_convention_warnings, tool_input_problems
from eap_schemas.capabilities import architect_step_kinds, collect_declared
from eap_schemas.tools import TOOL_DECLARATIONS
from eap_schemas.workflow_templates import (
    LICENCE_HEADER,
    WorkflowTemplate,
    compile_template,
    load_templates,
    side_effect_steps,
    unguarded_side_effects,
)
from eap_schemas.workflows import AgentStep, ToolStep, WorkflowSpec, walk_steps

DIRECTORY = Path(__file__).resolve().parents[3] / "examples" / "workflows" / "templates"
WAVE_1 = {
    "feed-digest", "page-change-monitor", "github-event-triage", "api-health-check", "inbound-lead-enrichment",
    "draft-judge-revise", "batch-summarise", "metrics-report",
}
TEMPLATES = {template.id: template for template in load_templates(DIRECTORY)}
SECRET = re.compile(r"secret:([A-Za-z0-9_.-]+)")
LOOKS_LIKE_A_CREDENTIAL = re.compile(r"sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|Bearer (?!secret:)[A-Za-z0-9._-]{16,}")
URL = re.compile(r"https?://[^\s\"'<>)\\]+")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


def example_host(host: str) -> bool:
    return host == "example.com" or host.endswith(".example.com")


@pytest.fixture(params=sorted(TEMPLATES))
def template(request) -> WorkflowTemplate:
    return TEMPLATES[request.param]


def compiled(template: WorkflowTemplate) -> WorkflowSpec:
    return compile_template(template)


def test_wave_1_is_exactly_the_eight_scenarios_each_in_a_file_of_its_name():
    assert set(TEMPLATES) == WAVE_1
    assert sorted(p.stem for p in DIRECTORY.glob("*.json")) == sorted(WAVE_1)
    assert all((DIRECTORY / f"{i}.json").is_file() and t.wave == 1 for i, t in TEMPLATES.items())


def test_it_says_it_is_ours_under_the_repository_licence(template):
    assert template.licence == LICENCE_HEADER and "Apache License 2.0" in LICENCE_HEADER


def test_it_compiles_and_passes_the_publish_checks(template):
    spec = compiled(template)
    assert tool_input_problems(spec) == []
    assert loop_limit_problems(spec) == []
    assert step_id_convention_warnings(spec) == []


def test_it_uses_only_available_capabilities_and_no_open_item(template):
    available = {e.id for e in collect_declared() if e.status == "available"}
    spec = compiled(template)
    for _, step in walk_steps(spec.steps):
        assert f"step.{step.type}" in available and step.type in architect_step_kinds()
        if isinstance(step, ToolStep):
            assert step.tool_id in TOOL_DECLARATIONS and f"tool.{step.tool_id}" in available, step.tool_id
    assert all(not agent.tools and not agent.mcp_tools for agent in template.agents)  # agents only read and write text
    assert all(agent.model is None for agent in template.agents)  # the tenant's model, never one we pick


def test_every_side_effect_is_behind_an_approval_or_the_dry_run_switch(template):
    spec = compiled(template)
    assert unguarded_side_effects(spec) == []
    if side_effect_steps(spec):
        assert spec.input_schema["properties"]["dry"] == {"type": "boolean", "description": spec.input_schema["properties"]["dry"]["description"]}
        assert "dry" in spec.input_schema["required"]  # there are no input defaults: every run chooses
        assert all(case.input["dry"] is True for case in template.eval.cases), "an eval case never acts"


def test_secrets_are_references_it_lists_sent_only_to_an_address_written_in_the_template(template):
    spec = compiled(template)
    text = template.model_dump_json()
    used = set()
    for _, step in walk_steps(spec.steps):
        if isinstance(step, ToolStep):
            found = SECRET.findall(json.dumps(step.input))
            used |= set(found)
            if found:
                assert isinstance(step.input["url"], str), f"{step.id}: a secret goes only to a literal url"
        if isinstance(step, AgentStep):
            assert not SECRET.search(json.dumps(step.input)), step.id
    assert used == {secret.name for secret in template.needs.secrets}
    assert not LOOKS_LIKE_A_CREDENTIAL.search(text)


def test_it_names_no_real_host_or_person(template):
    text = template.model_dump_json()
    hosts = {urlsplit(url).hostname or "" for url in URL.findall(text)}
    assert [h for h in hosts if not example_host(h) and h != "json-schema.org"] == []
    assert [d for d in EMAIL.findall(text) if not example_host(d)] == []


def test_it_has_an_eval_suite_whose_inputs_fit_the_workflow(template):
    spec = compiled(template)
    assert template.eval.cases and (template.eval.evaluators or all(c.evaluators for c in template.eval.cases))
    for value in (template.sample_input, *(case.input for case in template.eval.cases)):
        jsonschema.validate(value, spec.input_schema)
    assert len({case.name for case in template.eval.cases}) == len(template.eval.cases)


def test_a_webhook_template_says_how_to_map_the_payload(template):
    webhooks = [t for t in template.triggers if t.kind == "webhook"]
    if template.id in ("github-event-triage", "inbound-lead-enrichment"):
        (hook,) = webhooks
        assert set(hook.input_map) == set(compiled(template).input_schema["required"])
        assert hook.payload_schema["type"] == "object"
    else:
        assert webhooks == []


# ------------------------------------------------------------------------------------------- the guard itself


def _spec(steps, start="a"):
    return WorkflowSpec.model_validate({
        "name": "g", "input_schema": {"type": "object", "properties": {"dry": {"type": "boolean"}}},
        "start": start, "steps": steps})


def _post(step_id, next_=None, method="POST"):
    return {"id": step_id, "type": "tool", "tool_id": "http.request", "next": next_,
            "input": {"method": method, "url": "https://hooks.example.com/x"}}


def _gate(step_id, dry_next, act_next, right=True):
    return {"id": step_id, "type": "branch", "default": act_next, "cases": [
        {"when": {"op": "eq", "left": {"$ref": "input.dry"}, "right": right}, "next": dry_next}]}


def _end(step_id):
    return {"id": step_id, "type": "tool", "tool_id": "workflow.return", "input": {"value": 1}}


def _approval(step_id, next_, **extra):
    return {"id": step_id, "type": "approval", "prompt": "?", "timeout": 60, "next": next_, **extra}


def test_the_guard_finds_a_side_effect_that_nothing_holds_back():
    assert unguarded_side_effects(_spec([_post("a")])) == ["a"]
    assert unguarded_side_effects(_spec([_post("a", method="GET")])) == []
    assert unguarded_side_effects(_spec([_gate("a", "r", "p"), _post("p"), _end("r")])) == []
    assert unguarded_side_effects(_spec([_gate("a", "p", "r"), _post("p"), _end("r")])) == ["p"]  # dry acts
    assert unguarded_side_effects(_spec([_gate("a", "r", "p", right=False), _post("p"), _end("r")])) == ["p"]
    assert unguarded_side_effects(_spec([_approval("a", "p"), _post("p")])) == []
    assert unguarded_side_effects(_spec([_approval("a", "p", on_timeout="approve"), _post("p")])) == ["p"]
    skips = _approval("a", "p", on_timeout="continue", timeout_next="p")
    assert unguarded_side_effects(_spec([skips, _post("p")])) == ["p"]
    two_ways = [
        {"id": "a", "type": "branch", "default": "p",
         "cases": [{"when": {"op": "eq", "left": 1, "right": 1}, "next": "ok"}]},
        _approval("ok", "p"), _post("p")]
    assert unguarded_side_effects(_spec(two_ways)) == ["p"]  # one path reaches it unapproved


# ------------------------------------------------------------------------------------------- the page


def test_the_page_lists_every_template_with_its_secrets():
    page = (Path(__file__).resolve().parents[3] / "docs" / "workflows" / "templates.md").read_text(encoding="utf-8")
    for template in TEMPLATES.values():
        (row,) = [line for line in page.splitlines() if line.startswith(f"| [`{template.id}`]")]
        assert f"(../../examples/workflows/templates/{template.id}.json)" in row and template.title in row
        assert all(f"`{secret.name}`" in row for secret in template.needs.secrets), template.id
