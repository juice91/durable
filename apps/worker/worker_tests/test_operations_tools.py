"""The operations capability's two tools in the worker (`eap_worker.operations_tools`): `operations__find`, offered only to
a spec that lists `operations.propose`, and `operations__propose`, which after a person decided reads the minimal result.
The API is a stub here; the real one is exercised end to end in test_operations_e2e.py."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from eap_runtime import InMemorySideEffectStore, ToolRegistry
from eap_schemas import AgentSpec
from eap_schemas.architect import ARCHITECT_HANDOFF_TOOL_IDS, ARCHITECT_IMPORT_TOOL_IDS
from eap_schemas.operations import FIND_TOOL, OPERATIONS_TOOL_ID, PROPOSE_TOOL
from eap_worker import operations_tools as ot
from eap_worker.architect_allowlist import registry_tools
from eap_worker.platform_tools import register_platform_tools
from eap_worker.workflow_management import architect_child_spec

TENANT = "t_ops_tools"


def spec_with(*tools: str) -> AgentSpec:
    return AgentSpec.model_validate(
        {"name": "Bot", "instructions": "Help.", "model": {"provider": "test", "name": "echo"}, "tools": list(tools)})


class Api:
    """The `/agent-operations` area, in memory: the answers to `result` in order (the last one repeats)."""

    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str, dict[str, Any], str | None]] = []

    async def __call__(self, tenant_id: str, run_id: str, path: str, args: dict[str, Any], tool_call_id: str | None = None):
        self.calls.append((path, run_id, args, tool_call_id))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def ctx_for(call_id: str = "call_1", store: Any = None) -> Any:
    deps = SimpleNamespace(tenant_id=TENANT, run_id=uuid.uuid4(), side_effects=store or InMemorySideEffectStore())
    return SimpleNamespace(deps=deps, tool_call_id=call_id, run_step=1)


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    monkeypatch.setattr(ot, "POLL_SECONDS", 0.0)


def install(monkeypatch, *answers: dict[str, Any]) -> Api:
    api = Api(*answers)
    monkeypatch.setattr(ot, "call_operations", api)
    return api


async def propose(ctx, **over: Any) -> dict[str, Any]:
    args = {"operation": "run.cancel", "args": {"run_id": str(uuid.uuid4())}, "why": "It is stuck.", **over}
    return await ot.operations_propose(ctx, **args)


# ------------------------------------------------------------------------------------------------------ the toolset


def test_find_is_offered_only_with_the_tool():
    assert ot.operations_toolset_for_run(spec_with("clock.now")) is None
    assert isinstance(ot.operations_toolset_for_run(spec_with("clock.now", OPERATIONS_TOOL_ID)), ot.OperationsToolset)


@pytest.mark.asyncio
async def test_the_toolset_offers_one_read_tool_and_passes_the_query(monkeypatch):
    toolset = ot.operations_toolset_for_run(spec_with(OPERATIONS_TOOL_ID))
    ctx = ctx_for("find_1")
    tools = await toolset.get_tools(ctx)
    assert set(tools) == {FIND_TOOL} and tools[FIND_TOOL].tool_def.kind == "function"
    assert set(tools[FIND_TOOL].tool_def.parameters_json_schema["properties"]) == {"query"}
    api = install(monkeypatch, {"operations": [{"id": "run.cancel"}]})
    assert await toolset.call_tool(FIND_TOOL, {"query": "cancel"}, ctx, tools[FIND_TOOL]) == {"operations": [{"id": "run.cancel"}]}
    assert api.calls == [("find", str(ctx.deps.run_id), {"query": "cancel"}, "find_1")]


def test_propose_is_the_registered_tool_of_the_capability():
    registry = ToolRegistry()
    register_platform_tools(registry)
    declaration = registry.get_declaration(OPERATIONS_TOOL_ID)
    assert declaration.id == OPERATIONS_TOOL_ID and declaration.side_effect is False
    assert OPERATIONS_TOOL_ID.replace(".", "__") == PROPOSE_TOOL  # the name the model sees


# ------------------------------------------------------------------------------------------------------ the result


@pytest.mark.asyncio
async def test_propose_returns_the_recorded_result_after_approval(monkeypatch):
    api = install(monkeypatch, {
        "status": "succeeded", "code": None, "message": "version 2 is live", "ids": {"version": 2},
        "object": {"leak": "x"}, "card": "not for the model"})
    ctx = ctx_for("p1")
    assert await propose(ctx) == {"status": "succeeded", "code": None, "message": "version 2 is live", "ids": {"version": 2}}
    assert [c[0] for c in api.calls] == ["result"] and api.calls[0][3] == "p1"  # nothing but the result is asked


@pytest.mark.asyncio
async def test_propose_waits_while_the_proposal_is_claimed_then_reads_the_definite_status(monkeypatch):
    claimed = {"status": "pending", "code": "in_progress", "message": "The change is being made."}
    api = install(monkeypatch, claimed, claimed, {"status": "failed", "code": "runs_active", "message": "2 runs are active", "ids": {}})
    result = await propose(ctx_for("p2"))
    assert (result["status"], result["code"]) == ("failed", "runs_active")
    assert [c[0] for c in api.calls] == ["result"] * 3


@pytest.mark.asyncio
async def test_propose_stops_waiting_at_the_lease_and_says_so(monkeypatch):
    monkeypatch.setattr(ot, "WAIT_SECONDS", 0.0)
    api = install(monkeypatch, {"status": "pending", "code": "in_progress", "message": "The change is being made."})
    result = await propose(ctx_for("p3"))
    assert result["status"] == "pending" and len(api.calls) == 1  # the deadline had passed: one read, then the answer


@pytest.mark.asyncio
async def test_a_platform_that_does_not_answer_is_outcome_unknown_not_a_guess(monkeypatch):
    monkeypatch.setattr(ot, "WAIT_SECONDS", 0.0)
    install(monkeypatch, {"error": {"code": "management_unavailable", "message": "the platform did not answer"}})
    result = await propose(ctx_for("p4"))
    assert result["status"] == "outcome_unknown" and "check the current state before proposing again" in result["message"].lower()


@pytest.mark.asyncio
async def test_an_unknown_outcome_is_reported_not_retried(monkeypatch):
    api = install(monkeypatch, {
        "status": "outcome_unknown", "code": "outcome_unknown", "message": "The platform could not confirm it."})
    result = await propose(ctx_for("p5"))
    assert result["status"] == "outcome_unknown"
    assert "check the current state before proposing again" in result["message"].lower()
    assert len(api.calls) == 1  # never read again, never proposed again


@pytest.mark.asyncio
async def test_a_stored_refusal_is_what_the_model_reads(monkeypatch):
    install(monkeypatch, {"status": "refused", "code": "unknown_operation", "message": "there is no such operation"})
    assert await propose(ctx_for("p6"), operation="nope.nope") == {
        "status": "refused", "code": "unknown_operation", "message": "there is no such operation"}


@pytest.mark.asyncio
async def test_a_replayed_call_returns_its_recorded_result_and_calls_the_api_once(monkeypatch):
    api = install(monkeypatch, {"status": "succeeded", "code": None, "message": "done", "ids": {}})
    store = InMemorySideEffectStore()
    ctx = ctx_for("p7", store)
    first = await propose(ctx)
    again = await propose(ctx)  # the same run and call id, replayed
    assert first == again and len(api.calls) == 1
    other = ctx_for("p8", store)
    other.deps.run_id = ctx.deps.run_id
    await propose(other)
    assert len(api.calls) == 2  # another call id is another proposal


# ------------------------------------------------------------------------------------------------------ never granted


def test_handoff_and_import_resolver_specs_have_no_operations_tool():
    assert OPERATIONS_TOOL_ID not in ARCHITECT_HANDOFF_TOOL_IDS and OPERATIONS_TOOL_ID not in ARCHITECT_IMPORT_TOOL_IDS
    architect = {"name": "Architect", "instructions": "x", "model": {"provider": "test", "name": "echo"},
                 "tools": ["architect.save_workflow", OPERATIONS_TOOL_ID, "workflows.manage"]}
    child = json.loads(architect_child_spec(json.dumps(architect)))
    assert child["tools"] == ["architect.save_workflow"]


def test_the_architect_allowlist_never_offers_it():
    registry = ToolRegistry()
    register_platform_tools(registry)
    assert OPERATIONS_TOOL_ID in registry.tool_ids()
    offered = {t.id for t in registry_tools(registry, frozenset(registry.tool_ids()))}
    assert OPERATIONS_TOOL_ID not in offered and "workflows.manage" not in offered
    assert "secrets.request" in offered  # the control: a tool a person may grant is still offered
