"""The `mcp_tool` step: one tool of a registered MCP server, called with fixed arguments."""

from __future__ import annotations

from uuid import UUID

import pytest
from pydantic import ValidationError

from eap_schemas.architect import Allowlist, AllowlistMcpServer, ArchitectWorkflowSpec, compile_workflow
from eap_schemas.architect_restate import restate_workflow
from eap_schemas.architect_seed import filter_workflow_draft, normalize_workflow_draft
from eap_schemas.import_resolution import step_kind_lines
from eap_schemas.mcp import mcp_tool_schema_hash
from eap_schemas.permissions import grant_uses, implied_permissions
from eap_schemas.supervision import widening_reasons
from eap_schemas.workflows import McpToolStep, WorkflowSpec, canonical_workflow_hash, iter_refs

PIN = {"server_id": "00000000-0000-0000-0000-0000000000aa", "schema_hash": "a" * 64, "read_only": False}
STEP = {"id": "create_issue", "type": "mcp_tool", "server": "tracker", "tool": "create_issue",
        "input": {"title": {"$ref": "input.title"}}}


def _spec(*steps, **extra):
    return {"name": "x", "input_schema": {"type": "object", "properties": {"title": {"type": "string"}}},
            "start": steps[0]["id"], "steps": list(steps), **extra}


def _model(*steps):
    return WorkflowSpec.model_validate(_spec(*steps))


def test_the_step_round_trips_and_reads_its_input_refs():
    step = _model(STEP).steps[0]
    assert isinstance(step, McpToolStep)
    assert (step.server, step.tool, step.pin, step.on_error) == ("tracker", "create_issue", None, "fail")
    assert iter_refs(step) == ["input.title"]
    dumped = _model(STEP).model_dump(mode="json")["steps"][0]
    assert dumped == {**STEP, "next": None}
    assert _model(dumped).steps[0] == step


def test_a_draft_may_leave_the_server_out():
    step = {k: v for k, v in STEP.items() if k != "server"}
    dumped = _model(step).model_dump(mode="json")["steps"][0]
    assert "server" not in dumped
    assert _model(step).steps[0].server is None


@pytest.mark.parametrize("change", [
    {"tool": ""}, {"tool": "x" * 129}, {"server": ""}, {"server": "x" * 101}, {"on_error": "ignore"},
    {"pin": {"server_id": "nope", "schema_hash": "a" * 64, "read_only": False}},
    {"pin": {**PIN, "schema_hash": "zz"}}, {"headers": {}},
])
def test_bad_fields_are_refused(change):
    with pytest.raises(ValidationError):
        _model({**STEP, **change})


def test_a_template_input_and_on_error_continue_are_accepted():
    step = _model({**STEP, "input": {"title": {"$template": "Issue {{ input.title }}"}}, "on_error": "continue"}).steps[0]
    assert step.on_error == "continue"
    assert iter_refs(step) == ["input.title"]


def test_the_step_is_allowed_in_a_loop_body_and_in_a_parallel_branch():
    inner = {**STEP, "id": "inner", "input": {}}
    loop = {"id": "each", "type": "loop", "until": {"op": "exists", "left": {"$ref": "steps.inner.output"}},
            "max_iterations": 2, "body": {"start": "inner", "steps": [inner]}}
    assert _model(loop).steps[0].body.steps[0].tool == "create_issue"
    parallel = {"id": "both", "type": "parallel", "branches": ["a", "b"], "join": "end"}
    spec = _model(parallel, {**STEP, "id": "a", "input": {}}, {**STEP, "id": "b", "input": {}},
                  {"id": "end", "type": "tool", "tool_id": "clock.now"})
    assert [s.type for s in spec.steps] == ["parallel", "mcp_tool", "mcp_tool", "tool"]


def test_the_pin_is_kept_in_the_dump_and_left_out_of_the_hash():
    plain, pinned = _model(STEP), _model({**STEP, "pin": PIN})
    assert pinned.model_dump(mode="json")["steps"][0]["pin"] == PIN
    assert pinned.steps[0].pin.server_id == UUID(PIN["server_id"])
    assert canonical_workflow_hash(pinned) == canonical_workflow_hash(plain)
    inner = {**STEP, "id": "inner", "input": {}}

    def loop(step):
        return _model({"id": "each", "type": "loop", "until": {"op": "exists", "left": {"$ref": "steps.inner.output"}},
                       "max_iterations": 2, "body": {"start": "inner", "steps": [step]}})

    assert canonical_workflow_hash(loop({**inner, "pin": PIN})) == canonical_workflow_hash(loop(inner))
    assert canonical_workflow_hash(_model({**STEP, "tool": "other"})) != canonical_workflow_hash(plain)


def test_the_hash_keeps_a_literal_input_that_looks_like_a_pin():
    step = {**STEP, "input": {"steps": [{"type": "mcp_tool", "pin": 1}]}}
    other = {**STEP, "input": {"steps": [{"type": "mcp_tool", "pin": 2}]}}
    assert canonical_workflow_hash(_model(step)) != canonical_workflow_hash(_model(other))


def test_the_tool_schema_hash_covers_the_schema_and_the_read_only_hint():
    schema = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "integer"}}}
    reordered = {"properties": {"b": {"type": "integer"}, "a": {"type": "string"}}, "type": "object"}
    assert mcp_tool_schema_hash(schema, False) == mcp_tool_schema_hash(reordered, False)
    assert mcp_tool_schema_hash(schema, False) != mcp_tool_schema_hash(schema, True)
    assert mcp_tool_schema_hash(schema, False) != mcp_tool_schema_hash({**schema, "required": ["a"]}, False)
    assert len(mcp_tool_schema_hash({}, False)) == 64


def test_the_server_counts_as_used_so_publish_asks_for_its_grant():
    spec = _spec({**STEP, "input": {"token": "secret:tracker_token"}},)
    report = implied_permissions(spec, "workflow").permissions
    assert [(m.server, list(m.tools)) for m in report.mcp] == [("tracker", ["create_issue"])]
    uses = grant_uses(spec, "workflow")
    assert uses.mcp_servers == ("tracker",)
    assert uses.secrets == ("tracker_token",)
    assert grant_uses(_spec({"id": "t", "type": "mcp_tool", "tool": "x"}), "workflow").mcp_servers == ()


def test_a_new_server_and_a_new_server_tool_are_widening():
    none = _spec({"id": "t", "type": "tool", "tool_id": "clock.now"})
    one = _spec(STEP)
    other_tool = _spec({**STEP, "tool": "delete_issue"})
    assert "uses a new MCP server: tracker" in widening_reasons([none], [one])
    assert widening_reasons([one], [other_tool]) == ["calls a new MCP tool: tracker/delete_issue"]
    assert widening_reasons([one], [one]) == []


def _allowlist():
    return Allowlist(mcp_servers=(AllowlistMcpServer(id="tracker", name="tracker", tools=("create_issue",)),))


def _architect(step):
    return {"name": "x", "steps": [step]}


ARCHITECT_STEP = {"kind": "mcp_tool", "id": "create_issue", "server": "tracker", "tool": "create_issue",
                  "params": {"title": "{{input}}"}}


def test_the_architect_format_compiles_the_step_and_restates_it():
    compiled = compile_workflow(ArchitectWorkflowSpec.model_validate(_architect(ARCHITECT_STEP)), _allowlist())
    step = compiled.steps[0]
    assert isinstance(step, McpToolStep)
    assert (step.server, step.tool, step.input) == ("tracker", "create_issue", {"title": {"$ref": "input.input"}})
    stored = compiled.model_dump(mode="json")
    stored["steps"][0]["pin"] = PIN
    restated = restate_workflow(stored, slug="my-flow", agents={}, workflows={})
    assert restated["steps"][0] == ARCHITECT_STEP


def test_the_architect_format_keeps_a_step_without_a_server():
    step = {k: v for k, v in ARCHITECT_STEP.items() if k != "server"}
    compiled = compile_workflow(ArchitectWorkflowSpec.model_validate(_architect(step)), Allowlist())
    assert compiled.steps[0].server is None
    assert restate_workflow(compiled.model_dump(mode="json"), slug="my-flow", agents={}, workflows={})["steps"][0] == step


@pytest.mark.parametrize("change", [{"server": "other"}, {"tool": "delete_issue"}])
def test_the_architect_format_refuses_a_server_or_tool_that_was_not_offered(change):
    spec = ArchitectWorkflowSpec.model_validate(_architect({**ARCHITECT_STEP, **change}))
    with pytest.raises(ValueError, match="mcp_tool_not_allowed"):
        compile_workflow(spec, _allowlist())


def test_the_architect_format_takes_the_step_in_branches_and_bodies():
    spec = ArchitectWorkflowSpec.model_validate({"name": "x", "steps": [
        {"kind": "parallel", "id": "both", "branches": [{**ARCHITECT_STEP, "id": "a"}, {**ARCHITECT_STEP, "id": "b"}]},
        {"kind": "foreach", "id": "each", "items": ["x"], "max_items": 2, "body": {"steps": [
            {"kind": "foreach", "id": "inner", "items": ["y"], "max_items": 2,
             "body": {"steps": [{**ARCHITECT_STEP, "id": "leaf"}]}},
        ]}},
    ]})
    assert [b.kind for b in spec.steps[0].branches] == ["mcp_tool", "mcp_tool"]


def test_the_drafter_keeps_offered_steps_and_drops_the_others():
    flat = {"kind": "mcp_tool", "id": "create_issue", "server": "tracker", "tool": "create_issue", "params": {},
            "prompt": None, "agent": None}
    normal = normalize_workflow_draft(_architect(flat))
    assert normal["steps"][0] == {"kind": "mcp_tool", "id": "create_issue", "server": "tracker", "tool": "create_issue"}
    spec = ArchitectWorkflowSpec.model_validate({"name": "x", "steps": [
        ARCHITECT_STEP, {**ARCHITECT_STEP, "id": "gone", "tool": "delete_issue"},
    ]})
    kept, dropped = filter_workflow_draft(spec, _allowlist())
    assert [s.id for s in kept.steps] == ["create_issue"]
    assert dropped == [{"kind": "mcp_tool", "id": "tracker/delete_issue"}]


def test_the_step_kind_is_described_to_the_architect():
    assert any(line.startswith("mcp_tool: ") for line in step_kind_lines())
