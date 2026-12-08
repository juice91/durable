"""docs/architect-format.md is exact: its examples compile and pass the publish checks that need no database, and it
names every field, step kind, todo reason, error code and denied prefix of the formats.

It sits here because it checks the compiled examples with the run store's publish checks too; it needs no database."""

import json
import re
from pathlib import Path

import pytest

from eap_run_store.workflow_checks import step_id_convention_warnings, tool_input_problems
from eap_schemas.architect import (
    ARCHITECT_DENIED_TOOL_PREFIXES,
    RESERVED_AGENT_IDS,
    TODO_REASONS,
    Allowlist,
    AllowlistAgent,
    AllowlistMcpServer,
    AllowlistModel,
    AllowlistTool,
    AllowlistWorkflow,
    ArchitectAgentSpec,
    ArchitectApprovalStep,
    ArchitectBody,
    ArchitectForeachStep,
    ArchitectInputStep,
    ArchitectLoopStep,
    ArchitectMcpTool,
    ArchitectModelSettings,
    ArchitectStep,
    ArchitectWorkflowSpec,
    ArchitectWorkflowTool,
    compile_agent,
    compile_workflow,
)
from eap_schemas.capabilities import architect_step_kinds
from eap_schemas.workflows import TODO_TOOL_ID, ToolStep, walk_steps

ROOT = Path(__file__).resolve().parents[3]
DOC = (ROOT / "docs/architect-format.md").read_text(encoding="utf-8")
SOURCE = (ROOT / "packages/shared-schemas/src/eap_schemas/architect.py").read_text(encoding="utf-8")
EXAMPLES = {
    name: (kind, json.loads(body))
    for kind, name, body in re.findall(r"<!-- example: (agent|workflow) ([a-z-]+) -->\n```json\n(.*?)\n```", DOC, re.S)
}
ALLOWLIST = Allowlist(
    tools=tuple(AllowlistTool(id=i, title=i, description=i) for i in (
        "clock.now", "http.request", "feed.parse", "workflow.return")),
    models=(AllowlistModel(id="test:echo", provider="test"),),
    agents=(AllowlistAgent(id="writer", name="Writer", row_id="11111111-1111-4111-8111-111111111111"),),
    workflows=(AllowlistWorkflow(id="notify", name="Notify", published_version=1,
                                 row_id="33333333-3333-4333-8333-333333333333"),),
    mcp_servers=(AllowlistMcpServer(id="tracker", name="tracker", tools=("create_issue",)),),
    default_model="test:echo",
)
KINDS = {cls.model_fields["kind"].default: cls for cls in ArchitectStep.__origin__.__args__}


def section(title: str) -> str:
    """The text under a heading, up to the next heading of the same or a higher level."""
    match = re.search(rf"^(#+) {re.escape(title)}\n(.*?)(?=^#{{1,3}} |\Z)", DOC, re.M | re.S)
    assert match, f"no section {title!r}"
    return match.group(2)


def names(model) -> list[str]:
    return [info.alias or name for name, info in model.model_fields.items()]


def test_the_examples_are_there():
    assert sorted(kind for kind, _ in EXAMPLES.values()) == ["agent", "workflow", "workflow", "workflow"]


@pytest.mark.parametrize("name", sorted(n for n, (kind, _) in EXAMPLES.items() if kind == "agent"))
def test_an_agent_example_compiles(name):
    spec = compile_agent(ArchitectAgentSpec.model_validate(EXAMPLES[name][1]), ALLOWLIST)
    assert spec.name == EXAMPLES[name][1]["name"]


@pytest.mark.parametrize("name", sorted(n for n, (kind, _) in EXAMPLES.items() if kind == "workflow"))
def test_a_workflow_example_compiles_and_is_publishable_but_for_its_open_items(name):
    spec = compile_workflow(ArchitectWorkflowSpec.model_validate(EXAMPLES[name][1]), ALLOWLIST)
    assert tool_input_problems(spec) == []
    assert step_id_convention_warnings(spec) == []  # the examples follow the naming convention
    open_items = [s for _, s in walk_steps(spec.steps) if isinstance(s, ToolStep) and s.tool_id == TODO_TOOL_ID]
    assert bool(open_items) == (name == "converted-draft")


def test_the_examples_cover_every_kind_but_sleep():
    used = set()

    def walk(steps):
        for step in steps:
            used.add(step.get("kind", "agent"))
            walk(step.get("branches", []))
            walk(step.get("body", {}).get("steps", []))

    for kind, body in EXAMPLES.values():
        walk(body.get("steps", []))
    assert set(KINDS) - used == {"sleep"}


@pytest.mark.parametrize("model", [ArchitectAgentSpec, ArchitectMcpTool, ArchitectModelSettings, ArchitectWorkflowTool],
                         ids=lambda m: m.__name__)
def test_every_agent_field_is_documented(model):
    text = section("The agent format")
    assert [n for n in names(model) if f"`{n}`" not in text] == []


def test_every_workflow_field_is_documented():
    text = section("The workflow format")
    assert [n for n in names(ArchitectWorkflowSpec) if f"`{n}`" not in text] == []


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_every_field_of_every_step_kind_is_documented(kind):
    shared = {ArchitectForeachStep: "foreach", ArchitectLoopStep: "loop"}
    title = "`approval` and `input`" if KINDS[kind] in (ArchitectApprovalStep, ArchitectInputStep) else f"`{shared.get(KINDS[kind], kind)}`"
    text = section(title)
    assert [n for n in names(KINDS[kind]) if f"`{n}`" not in text] == []


def test_every_body_field_is_documented():
    text = section("Loop bodies")
    assert [n for n in names(ArchitectBody) if f'`"{n}"' not in text and f"`{n}`" not in text and f'"{n}":' not in text] == []


def test_the_kind_table_lists_every_kind():
    text = section("Step kinds")
    assert set(KINDS) == {*architect_step_kinds(), "todo"}
    assert [k for k in KINDS if f"| `{k}` |" not in text] == []


def test_every_todo_reason_prefix_and_reserved_id_is_listed():
    assert [r for r in TODO_REASONS if f"`{r}`" not in section("`todo`")] == []
    ids = section("Ids and the allowlist")
    assert [p for p in ARCHITECT_DENIED_TOOL_PREFIXES if f"`{p}`" not in ids] == []
    assert [i for i in RESERVED_AGENT_IDS if f"`{i}`" not in ids] == []


def test_every_compile_error_code_is_documented():
    codes = set(re.findall(r'ValueError\(\s*f?"([a-z_]+): ', SOURCE))
    assert {"agent_invalid", "workflow_invalid", "tool_not_allowed", "branch_next_not_allowed"} <= codes
    assert [c for c in sorted(codes) if f"`{c}`" not in section("Errors")] == []
