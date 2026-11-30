"""These store methods hand `text()` fixed SQL only: every value reaches the database as a bound parameter,
never as part of the statement. DB-free: it reads the source."""

from __future__ import annotations

import ast
import inspect
import textwrap

import pytest

from eap_run_store import knowledge, restore_quiesce, store

METHODS = [
    store.RunStore.chat_usage,
    knowledge.KnowledgeStore._active_chunk_count,
    restore_quiesce.RestoreQuiesceStore.release,
]


@pytest.mark.parametrize("method", METHODS, ids=lambda method: method.__qualname__)
def test_text_statements_are_literals(method):
    tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "text"
    ]
    built = [
        ast.unparse(call.args[0]) for call in calls
        if not (isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str))
    ]
    assert built == []
