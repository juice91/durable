"""Every approval decision goes through one service: nothing but eap_api.services.approvals records one, so no entry
point can decide without the preconditions (docs/iam.md, "Approvals"). A static check of the API's sources."""

from __future__ import annotations

import ast
from pathlib import Path

import eap_api

ROOT = Path(eap_api.__file__).parent
SERVICE = "services/approvals.py"
HELPER = "approvals.py"  # `decide` itself: it appends the event and wakes the run
# What records a decision or wakes the run that waits for one, below the service.
WRITES = {"append_tool_decision", "append_step_decision"}
WAKES = {"notify_approval", "notify_tool_approval"}


def _sources() -> list[tuple[str, ast.Module]]:
    return [(p.relative_to(ROOT).as_posix(), ast.parse(p.read_text())) for p in sorted(ROOT.rglob("*.py"))]


def _uses_decide(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == "eap_api.approvals" and any(a.name in ("decide", "*") for a in node.names):
                return True
            if node.module == "eap_api" and any(a.name == "approvals" for a in node.names):
                return True
        if isinstance(node, ast.Import) and any(a.name == "eap_api.approvals" for a in node.names):
            return True
    return False


def test_only_the_approval_service_calls_decide():
    callers = [name for name, tree in _sources() if _uses_decide(tree)]
    assert callers == [SERVICE]


def test_the_service_calls_decide_in_one_place():
    tree = dict(_sources())[SERVICE]
    aliases = {
        a.asname or a.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        and node.module == "eap_api.approvals" for a in node.names if a.name == "decide"
    }
    callers = [
        function.name for function in ast.walk(tree) if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in aliases
    ]
    assert callers == ["decide"]


def test_only_the_helper_records_a_decision_or_wakes_the_run():
    found: dict[str, set[str]] = {}
    for name, tree in _sources():
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in WRITES | WAKES:
                found.setdefault(name, set()).add(node.attr)
    assert found == {HELPER: WRITES | WAKES}
