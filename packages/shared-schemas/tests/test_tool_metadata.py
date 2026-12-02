"""What Studio's tool pickers need from every registered tool: a category, where it is usable and a one-line summary,
declared with the tool; and what a created agent is never offered because only a workflow step can use it."""

from __future__ import annotations

import pytest

from eap_schemas.architect import (
    WORKFLOW_ONLY_TOOL_IDS,
    Allowlist,
    AllowlistModel,
    ArchitectAgentSpec,
    ArchitectWorkflowSpec,
    compile_agent,
    compile_workflow,
    offer_tool,
)
from eap_schemas.architect_seed import filter_draft
from eap_schemas.tools import (
    HIDDEN_TOOL_DECLARATIONS,
    MAX_TOOL_SUMMARY_CHARS,
    TOOL_CATEGORIES,
    TOOL_DECLARATIONS,
)

ALL = {**TOOL_DECLARATIONS, **HIDDEN_TOOL_DECLARATIONS}


def offered(*ids: str) -> Allowlist:
    tools = tuple(offer_tool(i, ALL[i].title, ALL[i].description, side_effect=ALL[i].side_effect) for i in ids)
    return Allowlist(tools=tools, models=(AllowlistModel(id="test:echo", provider="test"),), default_model="test:echo")


@pytest.mark.parametrize("tool_id", sorted(ALL))
def test_every_registered_tool_declares_its_picker_metadata(tool_id: str) -> None:
    declaration = ALL[tool_id]
    assert declaration.category in TOOL_CATEGORIES
    assert declaration.usable_in in ("agent", "workflow", "both")
    assert declaration.summary and "\n" not in declaration.summary
    assert len(declaration.summary) <= MAX_TOOL_SUMMARY_CHARS


def test_the_generic_tools_are_apart_from_the_special_ones() -> None:
    category = {i: d.category for i, d in TOOL_DECLARATIONS.items()}
    assert [i for i, c in category.items() if c == "general"] == ["clock.now", "http.request", "json.query"]
    assert category["atproto.richtext"] == "integrations"
    assert category["text.check"] == category["html.extract"] == category["feed.parse"] == "content"


def test_an_allowlist_entry_carries_the_metadata_of_its_declaration() -> None:
    entry = offered("atproto.richtext").tools[0]
    declaration = ALL["atproto.richtext"]
    assert (entry.category, entry.usable_in, entry.summary) == ("integrations", "both", declaration.summary)
    assert entry.description == declaration.description  # what the model reads is unchanged


def test_a_tool_without_a_declaration_gets_neutral_metadata() -> None:
    entry = offer_tool("acme.lookup", "Lookup", "Looks a record up. Then more.")
    assert entry is not None
    assert (entry.category, entry.usable_in, entry.summary) == ("general", "both", "Looks a record up.")


def test_workflow_only_tools_come_from_the_declarations() -> None:
    assert set(WORKFLOW_ONLY_TOOL_IDS) == {i for i, d in ALL.items() if d.usable_in == "workflow"}
    assert set(WORKFLOW_ONLY_TOOL_IDS) == {"workflow.return", "workflow.history"}


@pytest.mark.parametrize("tool_id", ["workflow.return", "workflow.history"])
def test_a_created_agent_is_never_granted_a_workflow_only_tool(tool_id: str) -> None:
    allow = offered("clock.now", tool_id)
    spec = ArchitectAgentSpec(name="Helper", id="helper", instructions="Help.", tools=("clock.now", tool_id))
    with pytest.raises(ValueError, match=f"tool_not_allowed: {tool_id}"):
        compile_agent(spec, allow)
    cleaned, dropped = filter_draft(spec, allow)
    assert cleaned.tools == ("clock.now",) and dropped == [{"kind": "tool", "id": tool_id}]
    # A workflow tool step still may use it.
    workflow = ArchitectWorkflowSpec.model_validate(
        {"name": "Flow", "steps": [{"kind": "tool", "id": "ret_done", "tool": tool_id, "params": {"value": 1}}]}
    )
    assert compile_workflow(workflow, allow).steps[0].tool_id == tool_id


def test_unsafe_is_a_category_and_the_last_one() -> None:
    assert TOOL_CATEGORIES[0] == "general" and TOOL_CATEGORIES[-1] == "unsafe"
