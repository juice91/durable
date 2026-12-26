"""An Architect save writes what its restricted format states and keeps the rest of the draft (eap_schemas.architect).

`RICH` holds a value for EVERY AgentSpec field: a new field fails here until it has one, and is then shown to survive
a save."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from eap_schemas import AgentSpec, canonical_spec_hash
from eap_schemas.architect import (
    ARCHITECT_STATED_SECTIONS,
    ARCHITECT_WRITTEN_SECTIONS,
    Allowlist,
    AllowlistKnowledgeBase,
    AllowlistMcpServer,
    AllowlistModel,
    AllowlistTool,
    AllowlistWorkflow,
    ArchitectAgentSpec,
    compile_agent,
)
from eap_schemas.architect_seed import drafter_output_schema, filter_draft
from eap_schemas.output import OutputSpec

KB = "00000000-0000-0000-0000-0000000000a1"
WF = "00000000-0000-0000-0000-0000000000b1"
AGENT = "00000000-0000-0000-0000-0000000000c1"

ALLOWLIST = Allowlist(
    tools=(
        AllowlistTool(id="clock.now", title="Clock", description="Time"),
        AllowlistTool(id="http.request", title="HTTP", description="Call", requires_approval=True),
    ),
    mcp_servers=(AllowlistMcpServer(id="docs", name="docs", tools=("search",)),),
    knowledge_bases=(AllowlistKnowledgeBase(id=KB, name="Docs"),),
    models=(AllowlistModel(id="test:echo", provider="test"), AllowlistModel(id="test:other", provider="test")),
    workflows=(AllowlistWorkflow(id="digest", row_id=WF, name="Digest", published_version=1),),
)

RICH: dict[str, Any] = {
    "spec_version": 1,
    "name": "News",
    "instructions": "Read the feeds.",
    "model": {"provider": "test", "name": "echo"},
    # workflows.manage: a person's grant, which the Architect may not give.
    "tools": ["clock.now", "workflows.manage", "http.request"],
    "model_settings": {"temperature": 0.2, "max_tokens": 500, "top_p": 0.5, "max_steps": 7},
    "mcp_tools": [{"server": "docs", "tool": "search"}],
    "input_processors": [{"type": "pii_redact", "config": {"kinds": ["email"], "action": "redact"}}],
    "output_processors": [{"type": "max_length", "config": {"max_chars": 900}}],
    "step_processors": [{"type": "pii_redact", "config": {"kinds": ["email"], "action": "redact"}}],
    "stream_processors": [{"type": "pii_redact", "config": {"kinds": ["email"], "action": "redact"}}],
    "context_fields": [{"name": "tier", "type": "string"}],
    "accept_client_context": True,
    "knowledge_bases": [{"id": KB, "top_k": 3, "min_score": 0.25}],
    "memory": {"history": {"last_turns": 5}},
    "output": {"json_schema": {"type": "object", "properties": {"s": {"type": "string"}}}, "name": "report", "max_retries": 2},
    # clock.now needs no approval by the allowlist: a person added it.
    "approvals": {"tools": ["clock.now", "http.request", "docs/search"], "timeout_hours": 2},
    "limits": {"max_requests": 9},
    "fallback_models": [{"provider": "test", "name": "spare"}],
    "agent_tools": [{"agent_id": AGENT, "name": "helper"}],
    "workflow_tools": [{"workflow_id": WF, "name": "digest", "timeout_seconds": 60, "max_calls_per_run": 2}],
    "permissions": {"secrets": ["feed-token"]},
    "secrets": ["feed-token"],
    "connections": ["crm"],
    "supervision": {"change_approval": "first_publish", "digest": {"time": "08:30", "timezone": "Asia/Taipei"}},
    # which operations a Bot may propose: a person's setting, which the Architect may neither write nor drop.
    "operations": {"allow": ["agent.*", "run.cancel"]},
    "bot": {"template_id": "daily-news", "icon": "\U0001f4f0", "summary": "News."},
}


def draft() -> dict[str, Any]:
    return AgentSpec.model_validate(RICH).model_dump(mode="json")


def restated(**over: Any) -> ArchitectAgentSpec:
    """The rich draft as the restricted format reads it, without the Bot and supervision sections."""
    return ArchitectAgentSpec.model_validate({
        "name": "News", "instructions": "Read the feeds.", "model": "test:echo", "tools": ["clock.now", "http.request"],
        "mcp_tools": [{"server": "docs", "tool": "search"}], "knowledge_bases": [KB], "memory": True,
        "model_settings": {"temperature": 0.2, "max_tokens": 500},
        "workflow_tools": [{"workflow": WF, "name": "digest"}], "output_schema": RICH["output"]["json_schema"], **over,
    })


def saved(spec: ArchitectAgentSpec, before: dict[str, Any] | None) -> dict[str, Any]:
    return compile_agent(spec, ALLOWLIST, before).model_dump(mode="json")


def bare(**over: Any) -> ArchitectAgentSpec:
    return ArchitectAgentSpec(name="News", instructions="Read the feeds.", model="test:echo", **over)


def test_there_is_a_sample_for_every_agent_spec_field():
    assert set(RICH) == set(AgentSpec.model_fields), "give a new AgentSpec field a value in RICH"
    assert set(draft()) == set(AgentSpec.model_fields), "every sample must be one the dump keeps"
    assert set(ARCHITECT_WRITTEN_SECTIONS) | set(ARCHITECT_STATED_SECTIONS) <= set(AgentSpec.model_fields)


def test_saving_what_the_format_reads_changes_nothing():
    assert saved(restated(), draft()) == draft()
    full = restated(bot=RICH["bot"], supervision=RICH["supervision"])
    assert saved(full, draft()) == draft()


@pytest.mark.parametrize(
    "field", sorted(set(AgentSpec.model_fields) - set(ARCHITECT_WRITTEN_SECTIONS))
)
def test_a_section_the_save_does_not_state_is_kept(field):
    assert saved(bare(), draft())[field] == draft()[field]


def test_what_the_format_states_is_written_and_leaving_it_out_clears_it():
    after = saved(bare(), draft())
    for field in ("mcp_tools", "knowledge_bases", "workflow_tools", "memory", "output"):
        assert field not in after, field
    assert after["tools"] == ["workflows.manage"]  # the person's grant stays
    assert "approvals" not in after  # none of the gated tools is left
    assert after["model_settings"] == {"temperature": None, "max_tokens": None, "top_p": 0.5, "max_steps": 7}


def test_the_bot_and_supervision_sections_are_written_when_stated():
    after = saved(bare(bot={"summary": "Other."}, supervision={"notify_on": ["failure"]}), draft())
    assert after["bot"] == {"summary": "Other."}
    assert after["supervision"]["notify_on"] == ["failure"]
    assert after["supervision"]["change_approval"] == "every_change" and "digest" not in after["supervision"]
    # `{}` states the defaults: the section is gone, and the empty Bot section still marks a Bot.
    after = saved(bare(bot={}, supervision={}), draft())
    assert after["bot"] == {} and "supervision" not in after


def test_a_new_agent_can_be_a_bot_with_supervision():
    after = saved(bare(bot={"icon": "\U0001f4f0"}, supervision={"change_approval": "first_publish"}), None)
    assert after["bot"] == {"icon": "\U0001f4f0"}
    assert after["supervision"]["change_approval"] == "first_publish"
    plain = saved(bare(), None)
    assert "bot" not in plain and "supervision" not in plain


def test_an_approval_a_person_set_stays_while_its_tool_does():
    after = saved(bare(tools=("clock.now",)), draft())
    assert after["approvals"] == {"tools": ["clock.now"], "timeout_hours": 2}
    # A newly granted gated tool is added to what was there.
    after = saved(restated(), {**draft(), "approvals": {"tools": ["clock.now"]}})
    assert after["approvals"]["tools"] == ["clock.now", "http.request", "docs/search"]


def test_a_tool_the_architect_may_not_grant_is_kept_but_never_given():
    # Stating it again is not a refusal when the draft already has it, and does not list it twice.
    after = saved(bare(tools=("workflows.manage", "clock.now")), draft())
    assert sorted(after["tools"]) == ["clock.now", "workflows.manage"]
    for before in (None, {**draft(), "tools": ["clock.now"]}):
        with pytest.raises(ValueError, match="tool_not_allowed: workflows.manage"):
            saved(bare(tools=("workflows.manage",)), before)


def test_another_tool_the_allowlist_no_longer_offers_is_not_kept():
    before = {**draft(), "tools": ["clock.now", "gone.tool"], "approvals": None}
    assert saved(bare(tools=("clock.now",)), before)["tools"] == ["clock.now"]


def test_a_save_that_contradicts_a_kept_section_is_refused_not_trimmed():
    before = {**draft(), "fallback_models": [{"provider": "test", "name": "other"}]}
    with pytest.raises(ValueError, match="agent_invalid: .*primary model"):
        saved(bare().model_copy(update={"model": "test:other"}), before)


def test_the_drafter_may_answer_the_sections_and_filtering_keeps_them():
    schema = drafter_output_schema()
    assert {"bot", "supervision"} <= set(schema["properties"])
    assert not {"bot", "supervision"} & set(schema["required"])
    assert "pattern" not in json.dumps(schema)
    spec = bare(bot={}, supervision={"change_approval": "first_publish"})
    cleaned, _dropped = filter_draft(spec, ALLOWLIST)
    assert cleaned.bot == spec.bot and cleaned.supervision == spec.supervision


# ------------------------------------------------------------------------------------ output mode

SCHEMA = RICH["output"]["json_schema"]


def test_a_new_agent_without_a_mode_stores_none_and_hashes_as_before():
    spec = compile_agent(bare(output_schema=SCHEMA), ALLOWLIST, None)
    assert spec.model_dump(mode="json")["output"] == {"json_schema": SCHEMA}
    hand_written = AgentSpec.model_validate({
        "name": "News", "instructions": "Read the feeds.", "model": {"provider": "test", "name": "echo"},
        "output": {"json_schema": SCHEMA},
    })
    assert canonical_spec_hash(spec) == canonical_spec_hash(hand_written)


def test_a_stated_mode_is_written_to_a_new_agent():
    after = saved(bare(output_schema=SCHEMA, output_mode="prompted"), None)
    assert after["output"] == {"json_schema": SCHEMA, "mode": "prompted"}


def test_a_save_without_a_mode_keeps_the_draft_one_and_a_value_replaces_it():
    before = {**draft(), "output": {**RICH["output"], "mode": "native"}}
    assert saved(restated(), before)["output"] == before["output"]
    for mode in ("prompted", "tool"):  # "tool" is the way back to the default
        assert saved(restated(output_mode=mode), before)["output"] == {**before["output"], "mode": mode}


def test_a_mode_without_a_schema_is_refused_and_says_to_give_the_schema():
    with pytest.raises(ValidationError, match="output_mode needs output_schema: give the schema as well"):
        bare(output_mode="prompted")


def test_the_drafter_may_leave_the_mode_null_or_answer_one():
    schema = drafter_output_schema()
    assert "output_mode" not in schema["required"]
    mode = schema["properties"]["output_mode"]
    OutputSpec(json_schema=schema, mode="tool")  # still inside the structured-output subset
    assert mode["type"] == ["string", "null"]
    assert mode["enum"] == ["tool", "native", "prompted", None]  # without None in the enum, null would not match


def test_stated_secrets_replace_the_drafts_an_empty_list_clears_them_and_null_keeps_them():
    assert saved(bare(), draft())["secrets"] == ["feed-token"]
    assert saved(bare(secrets=["other_token"]), draft())["secrets"] == ["other_token"]
    assert "secrets" not in saved(bare(secrets=[]), draft())
    assert saved(bare(secrets=["a_token"]), None)["secrets"] == ["a_token"]
    assert "secrets" not in saved(bare(), None)


@pytest.mark.parametrize("bad", [["secret:x"], ["Upper"], ["a", "a"], [f"s{i}" for i in range(33)]])
def test_the_format_refuses_bad_secret_names(bad):
    with pytest.raises(ValidationError):
        bare(secrets=bad)
