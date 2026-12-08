"""The supervision-facts block (eap_worker.supervision_facts): every agent that lists `workflows.manage` gets the
platform's fixed block appended to its instructions; nothing else does; it is never stored; and it is a pure function
of the installed version, so a replay renders the same bytes. Real Postgres and the in-process worker (the `context` test
model answers with the instructions it was given)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from sqlalchemy import text

from eap_schemas.supervision_facts import BLOCK_CLOSE, BLOCK_OPEN_PREFIX, render_supervision_facts
from eap_schemas.system_context import BLOCK_CLOSE as CONTEXT_CLOSE
from eap_schemas.system_context import BLOCK_OPEN as CONTEXT_OPEN
from eap_worker.supervision_facts import (
    instructions_with_supervision_facts,
    strip_supervision_facts_messages,
    wants,
)
from worker_tests.test_architect_system_context import (  # noqa: F401 - fixtures
    architect_spec,
    builtin_agent,
    plane,
    run_agent,
)
from worker_tests.test_conversation import step_names
from worker_tests.test_processors_runtime import BASELINE

FACTS = render_supervision_facts()


def bot(**over: Any) -> dict[str, Any]:
    return {
        "name": "Bot", "instructions": "BASE-INSTRUCTIONS", "model": {"provider": "test", "name": "context"},
        "tools": ["workflows.manage"], **over,
    }


def stored_instructions(worker, run_id: uuid.UUID) -> list[str | None]:
    """The `instructions` of every stored request. (The `context` test model echoes them into its answer, so the stored
    response legitimately holds the block; what must be clean is the request, which is what history replays.)"""
    with worker.engine.connect() as conn:
        messages = conn.execute(text("SELECT messages FROM runs WHERE id = :r"), {"r": str(run_id)}).scalar_one()
    return [m.get("instructions") for m in messages if m.get("kind") == "request"]


# ------------------------------------------------------------------------------------------------ unit


def test_only_a_spec_listing_workflows_manage_gets_the_block():
    with_tool = SimpleNamespace(tools=["json.query", "workflows.manage"])
    without = SimpleNamespace(tools=["json.query"])
    assert wants(with_tool) and not wants(without) and not wants(SimpleNamespace(tools=()))
    assert instructions_with_supervision_facts("BASE", with_tool) == f"BASE\n\n{FACTS.text}"
    assert instructions_with_supervision_facts("", with_tool) == FACTS.text
    assert instructions_with_supervision_facts("BASE", without) == "BASE"


def test_the_stripper_removes_exactly_the_block_and_leaves_other_text():
    request = {"kind": "request", "instructions": f"BASE\n\n{FACTS.text}", "parts": []}
    only_block = {"kind": "request", "instructions": FACTS.text, "parts": []}
    other = {"kind": "response", "instructions": f"BASE\n\n{FACTS.text}"}  # only requests carry instructions
    out = strip_supervision_facts_messages([request, only_block, other, "not a dict"])
    assert out[0]["instructions"] == "BASE"
    assert out[1]["instructions"] is None
    assert out[2] is other and out[3] == "not a dict"
    assert strip_supervision_facts_messages(None) is None


# ---------------------------------------------------------------------------------------------- real runs


def test_a_bot_gets_the_block_after_its_instructions_and_it_is_never_stored(worker, client, tenant):
    run_id, row = run_agent(worker, client, tenant, bot())
    assert row["status"] == "completed", row["error"]
    assert row["output"] == f"Instructions: BASE-INSTRUCTIONS\n\n{FACTS.text}"
    assert stored_instructions(worker, run_id) == ["BASE-INSTRUCTIONS"]


def test_an_agent_without_the_capability_is_byte_identical_to_before(worker, client, tenant):
    plain = {"name": "Plain", "instructions": "BASE-INSTRUCTIONS", "model": {"provider": "test", "name": "context"}}
    run_id, row = run_agent(worker, client, tenant, plain)
    assert row["output"] == "Instructions: BASE-INSTRUCTIONS"
    assert step_names(worker.settings.dbos_system_schema, run_id) == BASELINE["echo"]


def test_the_block_adds_no_step_and_no_event(worker, client, tenant):
    plain_id, _ = run_agent(worker, client, tenant, {**bot(), "tools": []})
    bot_id, row = run_agent(worker, client, tenant, bot())
    assert row["status"] == "completed", row["error"]
    assert step_names(worker.settings.dbos_system_schema, bot_id) == step_names(worker.settings.dbos_system_schema, plain_id)


def test_a_replay_renders_the_same_bytes(worker, client, tenant):
    first = run_agent(worker, client, tenant, bot())[1]["output"]
    second = run_agent(worker, client, tenant, bot())[1]["output"]
    assert first == second and FACTS.version in first and render_supervision_facts().text == FACTS.text


def test_the_architect_keeps_its_own_block_and_an_architect_with_the_tool_gets_both(worker, client, tenant, plane):
    agent = builtin_agent(worker, tenant)
    _run, row = run_agent(worker, client, tenant, architect_spec(), agent)
    assert row["status"] == "completed", row["error"]
    assert CONTEXT_OPEN in row["output"] and BLOCK_OPEN_PREFIX not in row["output"]  # no capability, no facts block
    both = architect_spec(tools=[*architect_spec()["tools"], "workflows.manage"])
    run_id, row = run_agent(worker, client, tenant, both, agent)
    assert row["status"] == "completed", row["error"]
    output = row["output"]
    assert CONTEXT_OPEN in output and output.index(CONTEXT_CLOSE) < output.index(BLOCK_OPEN_PREFIX)
    assert output.endswith(BLOCK_CLOSE)
    assert stored_instructions(worker, run_id) == ["BASE-INSTRUCTIONS"]
