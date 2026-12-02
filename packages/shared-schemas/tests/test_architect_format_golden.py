"""Drafts written before the format grew compile to exactly the same bytes (P1 of the import design).

`golden/architect_format_v1.json` was captured from the compiler before the loop, approval, input and todo kinds were
added. Do not regenerate it to make a change pass: a difference means a stored draft would be saved differently.
"""

import json
from pathlib import Path

import pytest

from eap_schemas.architect import (
    Allowlist,
    AllowlistAgent,
    AllowlistTool,
    AllowlistWorkflow,
    ArchitectWorkflowSpec,
    compile_workflow,
)

GOLDEN = Path(__file__).parent / "golden" / "architect_format_v1.json"
WRITER = "11111111-1111-4111-8111-111111111111"
REVIEWER = "22222222-2222-4222-8222-222222222222"
CHILD = "33333333-3333-4333-8333-333333333333"

ALLOWLIST = Allowlist(
    tools=tuple(AllowlistTool(id=i, title=i, description=i) for i in (
        "clock.now", "http.request", "workflow.return", "json.query", "workflow.history")),
    agents=(AllowlistAgent(id="writer", name="Writer", row_id=WRITER),
            AllowlistAgent(id="reviewer", name="Reviewer", row_id=REVIEWER)),
    workflows=(AllowlistWorkflow(id="child", name="Child", published_version=2, row_id=CHILD),),
)


def _agent(step_id, agent="writer", prompt="{{input}}", **extra):
    return {"kind": "agent", "id": step_id, "agent": agent, "prompt": prompt, **extra}


DRAFTS: dict[str, dict] = {
    "chain": {"name": "Chain", "steps": [
        _agent("draft"), _agent("review", "reviewer", "Check this: {{previous}}"),
        {"kind": "tool", "id": "stamp", "tool": "clock.now", "params": {"note": "{{steps.draft}}", "n": 1}}]},
    "parallel": {"name": "Parallel", "steps": [
        {"kind": "parallel", "id": "both", "branches": [
            {"id": "a", "agent": "writer", "prompt": "{{input}}"},
            {"kind": "agent", "id": "b", "agent": "reviewer", "prompt": "A and B: {{input}}"}]},
        _agent("merge", prompt="A: {{steps.a}} B: {{steps.b}}")]},
    "branch_and_return": {"name": "Branch", "id": "branch-flow", "description": "d", "input_schema": {
        "type": "object", "properties": {"dry": {"type": "boolean"}}, "required": ["dry"]},
        "output_schema": {"type": "object"}, "max_run_duration": "PT2H", "steps": [
        {"kind": "tool", "id": "fetch", "tool": "http.request", "on_error": "continue",
         "params": {"method": "GET", "url": "https://api.example.com/x",
                    "headers": {"$template": {"X-N": "{{ input.dry }}"}}}},
        {"kind": "branch", "id": "fetch_gate", "default": "ret_failed", "cases": [
            {"when": {"all": [{"op": "eq", "left": {"$ref": "steps.fetch.output.ok"}, "right": True},
                              {"not": {"op": "eq", "left": {"$ref": "input.dry"}, "right": True}}]},
             "next": "shape"}]},
        {"kind": "tool", "id": "shape", "tool": "json.query", "next": "end",
         "params": {"data": {"$ref": "steps.fetch.output.json"}, "expression": "items"}},
        {"kind": "tool", "id": "ret_failed", "tool": "workflow.return", "params": {"value": {"ok": False}}}]},
    "sleep_and_call": {"name": "Wait and call", "steps": [
        _agent("pick", input={"prompt": {"$ref": "input.input"}}, prompt=None),
        {"kind": "sleep", "id": "nap", "duration": "PT5M"},
        {"kind": "workflow", "id": "collect", "workflow": "child", "version": 2, "params": {"topic": "{{previous}}"},
         "timeout": 3600, "on_timeout": "continue", "timeout_next": "ret_late"},
        {"kind": "tool", "id": "ret_done", "tool": "workflow.return", "params": {"value": "{{steps.collect}}"}},
        {"kind": "tool", "id": "ret_late", "tool": "workflow.return", "params": {"value": "late"}},
    ]},
}


def compiled(name: str) -> str:
    spec = ArchitectWorkflowSpec.model_validate(DRAFTS[name])
    return compile_workflow(spec, ALLOWLIST).model_dump_json()


@pytest.mark.parametrize("name", sorted(DRAFTS))
def test_an_existing_draft_compiles_to_the_same_bytes(name):
    assert compiled(name) == json.loads(GOLDEN.read_text(encoding="utf-8"))[name]
