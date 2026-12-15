"""The rules of the guarded tool call, over every registered tool.

- Every side-effect tool is on the side-effect ledger on every path: an agent run (the guard, or the tool's own
  reservation) and a workflow step or tool run.
- Which of a step's secret references its definition writes."""

from __future__ import annotations

import asyncio
import inspect
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from eap_runtime import InMemorySideEffectStore, default_registry
from eap_schemas.tools import TOOL_DECLARATIONS
from eap_worker import tool_run
from eap_worker.guarded_call import ToolPolicy, guarded_agent_call
from eap_worker.platform_tools import register_platform_tools
from eap_worker.workflow_eval import authored_references

REGISTRY = default_registry()
register_platform_tools(REGISTRY)
SIDE_EFFECT_TOOLS = sorted(t for t in REGISTRY.tool_ids() if REGISTRY.get_metadata(t)["side_effect"])


def _ctx(store: InMemorySideEffectStore) -> Any:
    deps = SimpleNamespace(tenant_id="t1", run_id=uuid.uuid4(), side_effects=store, guarded_calls=True)
    return SimpleNamespace(deps=deps, run_step=3, tool_call_id="call_1")


def test_there_are_side_effect_tools_to_check():
    assert {"http.request", "tickets.create", "kb.source.sync", "architect.publish_agent"} <= set(SIDE_EFFECT_TOOLS)


@pytest.mark.parametrize("tool_id", SIDE_EFFECT_TOOLS)
def test_an_agent_runs_side_effect_call_is_on_the_ledger(tool_id):
    policy = ToolPolicy.of(REGISTRY, tool_id)
    if policy.own_ledger:
        # The implementation reserves: itself, or through the one helper its module shares.
        func = REGISTRY.get(tool_id)
        source = inspect.getsource(func)
        if "_gated(" in source:
            source = inspect.getsource(func.__globals__["_gated"])
        assert "run_side_effect" in source, f"{tool_id} declares own_ledger and reserves no key"
        return
    store, ctx = InMemorySideEffectStore(), _ctx(InMemorySideEffectStore())
    ctx.deps.side_effects = store
    calls: list[dict] = []

    async def call(args):
        calls.append(args)
        return {"done": True}

    async def twice():
        args = {"method": "POST"}
        return [await guarded_agent_call(ctx, policy, args, call) for _ in range(2)]

    assert asyncio.run(twice()) == [{"done": True}] * 2
    assert len(calls) == 1  # the second answer came from the ledger
    assert store.reserve(f"{ctx.deps.run_id}:m2:call_1") == ("completed", {"value": {"done": True}})


# A call of each declared side-effect tool (only a declared tool can be a workflow step or a tool run).
STEP_ARGS = {
    "http.request": {"method": "POST", "url": "https://a.example/"},
    "http.request_unsafe": {"method": "POST", "url": "http://erp.test.svc/"},
    "kb.source.sync": {"source_id": "s-1", "mode": "full"},
    "secrets.request": {"name": "token", "purpose": "post"},
    "tickets.create": {"title": "t", "body": "b"},
}


def test_every_declared_side_effect_tool_has_a_step_call():
    assert sorted(STEP_ARGS) == sorted(t for t, d in TOOL_DECLARATIONS.items() if d.side_effect)


@dataclass(frozen=True)
class _Deps:
    """What the call takes of `RunDeps`."""

    run_id: str
    side_effects: Any = None


@pytest.mark.parametrize("tool_id", sorted(STEP_ARGS))
def test_a_workflow_steps_side_effect_call_is_on_the_ledger(tool_id, monkeypatch):
    registry = default_registry()
    register_platform_tools(registry)
    calls: list[dict] = []

    def stub(**kwargs):
        calls.append(kwargs)
        return {"done": True}

    _func, declaration, metadata = registry._tools[tool_id]
    registry._tools[tool_id] = (stub, declaration, metadata)
    store = InMemorySideEffectStore()
    runtime = SimpleNamespace(registry=registry, engine=None, tool_deps_for=lambda r, t: _Deps(run_id=r))
    monkeypatch.setattr(tool_run, "get_runtime", lambda: runtime)
    monkeypatch.setattr(tool_run, "PostgresSideEffectStore", lambda engine, tenant_id, *, run_id: store)

    async def twice():
        loop = asyncio.get_running_loop()

        def call():
            return tool_run.call_tool_guarded(
                "r1", "t1", tool_id, STEP_ARGS[tool_id], True, guard_key="r1:step", tool_call_id="wf_step",
                crash_name="after_workflow_tool_call", loop=loop,
            )

        return [await asyncio.to_thread(call) for _ in range(2)]

    assert asyncio.run(twice()) == [{"done": True}] * 2
    assert len(calls) == 1
    assert store.reserve("r1:step") == ("completed", {"value": {"done": True}})


def test_only_a_get_of_http_request_is_repeatable():
    policy = ToolPolicy.of(REGISTRY, "http.request")
    assert not policy.needs_ledger({"method": "GET"})
    assert all(policy.needs_ledger({"method": m}) for m in ("POST", "PUT", "PATCH", "DELETE"))
    repeatable = [t for t in SIDE_EFFECT_TOOLS if ToolPolicy.of(REGISTRY, t).repeatable_when]
    assert repeatable == ["http.request", "http.request_unsafe"]


def test_a_provider_reusing_a_call_id_is_another_call():
    policy = ToolPolicy(side_effect=True)
    ctx = _ctx(InMemorySideEffectStore())
    answers = iter([1, 2])

    async def call(args):
        return next(answers)

    async def two_requests():
        first = await guarded_agent_call(ctx, policy, {}, call)
        ctx.run_step += 1
        return [first, await guarded_agent_call(ctx, policy, {}, call)]

    assert asyncio.run(two_requests()) == [1, 2]


def test_a_run_from_before_the_rule_adds_no_ledger_row():
    ctx = _ctx(InMemorySideEffectStore())
    ctx.deps.guarded_calls = False
    answers = iter([1, 2])

    async def call(args):
        return next(answers)

    async def twice():
        return [await guarded_agent_call(ctx, ToolPolicy(side_effect=True), {}, call) for _ in range(2)]

    assert asyncio.run(twice()) == [1, 2]


HTTP = TOOL_DECLARATIONS["http.request"].secret_args


@pytest.mark.parametrize(
    ("template", "written"),
    [
        ({"json": {"a": ["secret:x"]}}, [[["json", "a", 0], "x"]]),
        ({"headers": {"A": "Bearer secret:x"}}, [[["headers", "A"], "x"]]),
        ({"url": "secret:x"}, []),  # a position that never resolves
        ({"json": "Bearer secret:x"}, []),  # a reference inside text resolves only in a header
        ({"json": {"$ref": "input.a"}, "headers": {"$ref": "input.h"}}, []),
        ({"json": {"$template": "secret:x"}}, [[["json"], "x"]]),
        ({"json": {"$template": {"k": "secret:x", "d": "{{input.a}}"}}}, [[["json", "k"], "x"]]),
        ({"json": {"$template": "{{input.a}}"}}, []),
        ({"headers": {"A": {"$template": "Bearer secret:x {{input.a}}"}}}, [[["headers", "A"], "x"]]),
        ({"headers": {"A": {"$template": "Bearer secret:{{input.a}}"}}}, []),  # a computed name
        ({"headers": {"A": {"$template": "Bearer secret:x{{input.a}}"}}}, []),  # a name data could extend
    ],
)
def test_the_references_a_steps_definition_writes(template, written):
    assert authored_references(template, HTTP) == written
