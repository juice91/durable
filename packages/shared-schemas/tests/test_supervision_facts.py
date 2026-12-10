"""The platform's supervision-facts block (`eap_schemas.supervision_facts`): what it must say, what it must not hold,
its size, and that its version id follows its text."""

from __future__ import annotations

import re

from eap_schemas.supervision import WORKFLOW_MANAGEMENT_ACTIONS, WORKFLOW_MANAGEMENT_TOOL_PREFIX
from eap_schemas.supervision_facts import (
    BLOCK_CLOSE,
    BLOCK_OPEN_PREFIX,
    MAX_BLOCK_CHARS,
    facts_version,
    render_supervision_facts,
    wants_supervision_facts,
)
from eap_schemas.system_context import _KEYISH, estimate_tokens


def text() -> str:
    """The block with its line wraps flattened, so a phrase is found wherever the body wraps it."""
    return " ".join(render_supervision_facts().text.split())


def test_the_block_is_delimited_and_carries_its_version():
    facts = render_supervision_facts()
    assert facts.text.startswith(f'{BLOCK_OPEN_PREFIX} version="{facts.version}">')
    assert facts.text.endswith(BLOCK_CLOSE)
    assert re.fullmatch(r"[0-9a-f]{12}", facts.version)
    assert "platform-provided and current for this deployment" in facts.text
    assert f"(version {facts.version})" in facts.text


def test_it_names_every_tool_the_agent_has():
    for action in WORKFLOW_MANAGEMENT_ACTIONS:
        if action.startswith("schedule_"):
            continue  # grouped below
        assert WORKFLOW_MANAGEMENT_TOOL_PREFIX + action in text(), action
    for tool in ("schedule_list", "schedule_create", "schedule_resume", "schedule_pause", "schedule_delete"):
        assert WORKFLOW_MANAGEMENT_TOOL_PREFIX + tool in text(), tool


def test_it_says_what_the_agent_cannot_do_and_that_a_person_decides():
    t = text()
    assert "create or change agents" in t
    assert "decide an approval" in t
    assert "running step's output before the step ends" in t
    assert "cancel a run (without the operations.propose tool)" in t  # a card can cancel it: see the proposing section
    assert "wait for a person" in t
    assert "Never route around a card" in t


def test_it_says_what_the_architect_can_do_and_when_to_hand_over():
    t = text()
    assert "drafts and publishes workflows and agents" in t
    assert "a publish always waits for a person" in t
    assert "JMESPath dialect" in t
    assert "workflow_definition problem, a new agent or an expression" in t
    assert "workflows__ask_architect" in t


def test_run_facts_come_only_from_run_records():
    t = text()
    assert "only from workflows__runs and workflows__run_detail" in t
    assert "Never assert a failure, a timeout or a provider outage without a run record" in t
    for klass in ("model_provider", "external_service", "platform"):
        assert klass in t
    assert "change nothing" in t


def test_the_first_line_says_the_block_is_not_run_output():
    assert render_supervision_facts().text.splitlines()[1].endswith("It is not data from a run.")


def test_it_teaches_the_filter_scope_rule_and_root():
    t = text()
    assert "[?...]" in t
    assert "never from the top of the data" in t
    assert "root()" in t
    assert "items[?!contains(root().seen, uri)]" in t


def test_block_points_at_find_and_names_the_card():
    t = text()
    assert "operations__find" in t and "operations__propose" in t
    assert "nothing changes until a person approves the card" in t
    assert "check the current state before proposing again" in t
    assert "do not propose it again at once" in t


def test_block_names_no_operation_that_find_does_not_list():
    # The list of operations changes with the platform; operations__find is where a Bot reads it, so the block names none.
    assert not re.search(r"\b(agent|workflow|run|architect|secret|webhook|mcp_server|kb)\.[a-z_]+", text())
    assert "operations__find lists the operations you may propose" in text()


def test_block_says_a_card_may_ask_for_a_value_a_pick_or_a_file_and_the_bot_never_sees_it():
    t = text()
    assert "A card may ask the person for a value, a pick of a stored secret or a file" in t
    assert "You never see or send it" in t
    assert "a value in your arguments is refused" in t


def test_block_says_tier_3_needs_the_person_the_bot_acts_for():
    t = text()
    assert "A tier 3 proposal needs the person you act for, signed in, within an hour" in t
    assert "nobody else can approve it" in t


def test_cancelling_a_run_is_beyond_the_bot_only_without_the_propose_tool():
    cannot = text().split("What you cannot do:", 1)[1].split("Proposing (", 1)[0]
    assert "cancel a run (without the operations.propose tool)" in cannot


def test_find_says_it_lists_which_operations_may_be_proposed():
    assert "operations__find lists the operations you may propose, with their tier" in text()


def test_the_proposing_section_says_it_needs_the_tool():
    assert "only with the operations.propose tool" in text()


def test_it_holds_no_secret_shaped_text_and_no_tenant_text():
    t = text()
    assert not _KEYISH.search(t)
    assert not re.search(r"(?i)(api[_-]?key|password|bearer\s+\S{8,}|secret:\w+)", t)
    assert t.count("<") == 2 and t.count(">") == 2  # only the opening and closing tag


def test_it_stays_within_its_size_budget():
    t = render_supervision_facts().text
    assert len(t) <= MAX_BLOCK_CHARS
    assert estimate_tokens(t) <= MAX_BLOCK_CHARS // 4
    assert 25 <= len(t.splitlines()) <= 50


def test_it_is_deterministic_and_the_version_follows_the_text():
    assert render_supervision_facts() == render_supervision_facts()
    base = render_supervision_facts("one fact\n")
    assert base.version == facts_version("one fact\n")
    assert render_supervision_facts("one fact\n").text == base.text
    changed = render_supervision_facts("one fact, changed\n")
    assert changed.version != base.version
    assert changed.text != base.text
    assert base.version in base.text and changed.version in changed.text


def test_only_a_tool_list_with_workflows_manage_wants_it():
    assert wants_supervision_facts(["workflows.manage"])
    assert wants_supervision_facts(("json.query", "workflows.manage"))
    assert not wants_supervision_facts(["json.query"])
    assert not wants_supervision_facts([])
    assert not wants_supervision_facts(None)
    assert not wants_supervision_facts("workflows.manage")  # a string is not a tool list


def test_an_agent_with_only_operations_propose_gets_the_block():
    assert wants_supervision_facts(["operations.propose"])
    assert wants_supervision_facts(("json.query", "operations.propose"))
    assert not wants_supervision_facts(["operations.propos"])
