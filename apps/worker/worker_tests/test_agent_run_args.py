"""`eap.agent_run`'s start arguments are defined once (DB-free).

DBOS stores the workflow's inputs and replays them into the next release, so `agent_run`'s signature is frozen and every
start passes the same six values positionally, in order. `eap_schemas.agent_run.AgentRunArgs` is the one definition; these
tests hold the signature to it and every start (production and tests) to `*args.positional()`.
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
from pathlib import Path

import pytest

from eap_schemas.agent_run import AgentRunArgs
from eap_worker.workflow import agent_run

ROOT = Path(__file__).resolve().parents[3]
SCANNED = ("apps", "packages", "plugins", "tests")
SKIPPED_PARTS = {".venv", "node_modules", ".git", "__pycache__", ".dev"}
# Starts that deliberately keep an old call shape (an old-format checkpoint): path -> reason. Empty: there are none.
ALLOWED = {
    "apps/api/api_tests/test_input_hardening_acceptance.py": (
        "re-enqueues, on a real worker, the (options, args) the fake DBOS recorded from the launcher's own start"
    ),
}

# Callables that start a workflow given as their first argument, and how many arguments sit between it and the
# workflow's own: `DBOS.start_workflow(wf, *args)`, `run_queue.start_run(wf, run_id, tenant_id, *args)`.
STARTERS_BY_WORKFLOW = {
    "start_workflow": 0,
    "start_workflow_async": 0,
    "enqueue_workflow": 0,
    "enqueue_workflow_async": 0,
    "start_run": 2,
}


def _sources():
    for top in SCANNED:
        for path in sorted((ROOT / top).rglob("*.py")):
            if not SKIPPED_PARTS.intersection(path.relative_to(ROOT).parts):
                yield path


def _name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else None


def _is_positional_unpack(node: ast.expr) -> bool:
    """`*<something>.positional()`"""
    return (
        isinstance(node, ast.Starred)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == "positional"
        and not node.value.args
        and not node.value.keywords
    )


def _passes_only_positional(args: list[ast.expr], keywords: list[ast.keyword], leading: int) -> bool:
    return len(args) == leading + 1 and _is_positional_unpack(args[-1]) and not keywords


def _agent_run_names(tree: ast.AST) -> set[str]:
    """Module-level names bound to the workflow name `"eap.agent_run"` in this file (`WORKFLOW_NAME`, `AGENT_RUN`)."""
    return {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and node.value.value == "eap.agent_run"
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _mentions_agent_run(function: ast.AST, names: set[str]) -> bool:
    for node in ast.walk(function):
        if isinstance(node, ast.Constant) and node.value == "eap.agent_run":
            return True
        if isinstance(node, ast.Name) and node.id in names:
            return True
    return False


def agent_run_start_violations(tree: ast.AST) -> list[tuple[int, str]]:
    """Calls that start or call `agent_run` without `*<something>.positional()` as the whole argument list."""
    found: list[tuple[int, str]] = []
    scopes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))] or [tree]
    names = _agent_run_names(tree)
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        callee = _name(call.func)
        # agent_run(...) itself
        if isinstance(call.func, ast.Name) and call.func.id == "agent_run":
            if not _passes_only_positional(call.args, call.keywords, 0):
                found.append((call.lineno, "agent_run(...)"))
        # a starter given the workflow function: DBOS.start_workflow_async(agent_run, ...), run_queue.start_run(agent_run, ...)
        elif callee in STARTERS_BY_WORKFLOW and call.args and _name(call.args[0]) == "agent_run":
            if not _passes_only_positional(call.args[1:], call.keywords, STARTERS_BY_WORKFLOW[callee]):
                found.append((call.lineno, f"{callee}(agent_run, ...)"))
    # a DBOS client enqueue(options, *args) in a function that names the agent-run workflow
    for scope in scopes:
        if not _mentions_agent_run(scope, names):
            continue
        for call in (n for n in ast.walk(scope) if isinstance(n, ast.Call)):
            if _name(call.func) == "enqueue" and call.args and not _passes_only_positional(call.args[1:], call.keywords, 0):
                found.append((call.lineno, "client.enqueue(options, ...)"))
    return sorted(set(found))


def start_run_step_violations(tree: ast.AST) -> list[int]:
    return [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and _name(n.func) == "start_run_step" and (n.args or any(k.arg is None for k in n.keywords))
    ]


def test_agent_run_parameters_are_agent_run_args_fields_in_order():
    parameters = list(inspect.signature(agent_run).parameters.values())
    fields = dataclasses.fields(AgentRunArgs)
    assert [p.name for p in parameters] == [f.name for f in fields]
    assert [p.default for p in parameters] == [inspect.Parameter.empty] * len(parameters)  # no defaults: frozen
    assert [f.name for f in fields] == ["run_id", "tenant_id", "agent_id", "version", "spec_json", "input_text"]
    assert [f.type for f in fields] == ["str", "str", "str", "int", "str | dict[str, Any]", "str"]


def test_positional_is_the_stored_order_and_callers_must_use_keywords():
    args = AgentRunArgs(run_id="r", tenant_id="t", agent_id="a", version=3, spec_json='{"s": 1}', input_text="in")
    assert args.positional() == ("r", "t", "a", 3, '{"s": 1}', "in")
    with pytest.raises(TypeError):
        AgentRunArgs("r", "t", "a", 3, "s", "in")  # type: ignore[misc]  # keyword-only
    with pytest.raises(dataclasses.FrozenInstanceError):
        args.version = 4  # type: ignore[misc]


def test_every_agent_run_start_passes_args_positional():
    offenders = []
    for path in _sources():
        relative = str(path.relative_to(ROOT))
        if relative in ALLOWED or relative == str(Path(__file__).relative_to(ROOT)):
            continue
        source = path.read_text(encoding="utf-8")
        if "agent_run" not in source and "WORKFLOW_NAME" not in source and "AGENT_RUN" not in source:
            continue
        offenders += [f"{relative}:{line}: {what}" for line, what in agent_run_start_violations(ast.parse(source))]
    assert not offenders, "start agent_run with `*AgentRunArgs(...).positional()` only:\n" + "\n".join(offenders)


def test_start_run_step_is_called_with_keywords_only():
    offenders = []
    for path in _sources():
        source = path.read_text(encoding="utf-8")
        if "start_run_step" in source:
            offenders += [f"{path.relative_to(ROOT)}:{line}" for line in start_run_step_violations(ast.parse(source))]
    assert not offenders, "call start_run_step with keyword arguments:\n" + "\n".join(offenders)


# The scan itself: it must catch each shape of a hand-written start and leave the allowed ones alone.
BAD = {
    "dbos start": "async def f():\n    await DBOS.start_workflow_async(agent_run, a, b, c, d, e, f)\n",
    "queue start": "async def f():\n    await run_queue.start_run(agent_run, r, t, r, t, a, v, s, i)\n",
    "client enqueue": "def f(c):\n    c.enqueue({'workflow_name': 'eap.agent_run'}, r, t, a, v, s, i)\n",
    "launcher enqueue": "WORKFLOW_NAME = 'eap.agent_run'\ndef f(c):\n    options = o(WORKFLOW_NAME)\n    c.enqueue(options, r, t, a, v, s, i)\n",
    "direct": "async def f():\n    await agent_run(r, t, a, v, s, i)\n",
    "extra argument": "async def f():\n    await DBOS.start_workflow_async(agent_run, *A().positional(), x)\n",
    "keywords": "async def f():\n    await DBOS.start_workflow_async(agent_run, run_id=r)\n",
}
GOOD = {
    "dbos start": "async def f():\n    await DBOS.start_workflow_async(agent_run, *A(run_id=r).positional())\n",
    "queue start": "async def f():\n    await run_queue.start_run(agent_run, r, t, *A(run_id=r).positional())\n",
    "client enqueue": "def f(c):\n    c.enqueue({'workflow_name': 'eap.agent_run'}, *A(run_id=r).positional())\n",
    "other workflow": "def f(c):\n    c.enqueue(o(TOOL_WORKFLOW_NAME), r, t, i, j)\n",
    "another workflow's WORKFLOW_NAME": "WORKFLOW_NAME = 'eap.kb_source_sync'\ndef f(c):\n    c.enqueue(o(WORKFLOW_NAME), r, t, s)\n",
    "generic hand-off": "def f(c):\n    c.enqueue(options, *args)\n",
}


@pytest.mark.parametrize("name", sorted(BAD))
def test_the_scan_flags_a_hand_written_start(name):
    assert agent_run_start_violations(ast.parse(BAD[name]))


@pytest.mark.parametrize("name", sorted(GOOD))
def test_the_scan_accepts_a_start_through_agent_run_args(name):
    assert not agent_run_start_violations(ast.parse(GOOD[name]))


def test_the_start_run_step_scan_flags_a_positional_call():
    assert start_run_step_violations(ast.parse("x = start_run_step(a, b, c, 1, 'i', s)"))
    assert not start_run_step_violations(ast.parse("x = start_run_step(run_id=a, tenant_id=b)"))
