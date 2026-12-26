"""`kb.originals.move` is for workflow tool steps only: an agent run that names it is not built, a tool test run of
it is rejected by the worker, and a workflow step's call is never left on the side-effect ledger."""

from __future__ import annotations

import asyncio

import pytest

from eap_runtime import ToolNotAllowedError, check_spec_tools
from eap_schemas import AgentSpec
from eap_worker.guarded_call import ToolPolicy
from eap_worker.tool_run import check_tool_step

TOOL = "kb.originals.move"
ARGS = {"knowledge_base_id": "00000000-0000-4000-8000-000000000000"}


def test_an_agent_run_that_names_the_tool_is_not_built(worker):
    spec = AgentSpec.model_validate({"name": "A", "instructions": "x", "model": {"provider": "test", "name": "echo"},
                                     "tools": [TOOL]})
    with pytest.raises(ToolNotAllowedError):
        check_spec_tools(spec, worker.registry, {TOOL})


def test_a_tool_run_is_rejected_and_a_workflow_step_is_not(worker):
    async def check(**kwargs):
        return await check_tool_step(TOOL, ARGS, **kwargs)

    assert asyncio.run(check(hidden_ok=True))["rejected"] == "tool_not_allowed"  # the tool run's path
    assert asyncio.run(check())["rejected"] is None


def test_a_call_cut_off_midway_is_made_again_not_left_unknown(worker):
    policy = ToolPolicy.of(worker.registry, TOOL)
    assert policy.side_effect and not policy.needs_ledger(ARGS)
