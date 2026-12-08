"""Product code hands SQLAlchemy's `text()` fixed SQL: values are bound parameters and identifiers come from
SQLAlchemy constructs. A statement assembled by formatting or concatenation needs an entry below, with its
reason. DB-free: it reads the sources (apps, packages, plugins), not their tests."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_STORE = "packages/run-store/src/eap_run_store/"
_FIXED = "optional clauses written out in the function and chosen by the code; every value is bound"
_COLUMNS = "a column list from a constant of the module"
_LOCK = "the row lock clause, a literal at every call"
_EXPLAIN = "EXPLAIN prefixed to the statement the search runs, with the same bound parameters"
_LIVE_TURN = "embeds the fixed live-turn predicate shared by the three retention locks"

# (file, function) -> (number of such statements, why they stay)
ALLOWED: dict[tuple[str, str], tuple[int, str]] = {
    ("packages/db/src/eap_db/migrations/versions/0029_kb_sources.py", "_jsonb"): (
        1, "a merged migration is never edited; the default is a constant of that file",
    ),
    (_STORE + "knowledge.py", "explain_search"): (1, _EXPLAIN),
    (_STORE + "memory.py", "explain_search_recall"): (1, _EXPLAIN),
    (_STORE + "memory.py", "_delete_embeddings_batch"): (1, _LIVE_TURN),
    (_STORE + "memory.py", "_delete_resource_notes_batch"): (1, _LIVE_TURN),
    (_STORE + "memory.py", "_delete_conversation_rows_batch"): (1, _LIVE_TURN),
    (_STORE + "knowledge.py", "_scrub_search_tester_runs"): (1, _FIXED),
    (_STORE + "knowledge.py", "request_reingest"): (1, _FIXED),
    (_STORE + "knowledge.py", "attach_ingest_run"): (1, _FIXED),
    (_STORE + "knowledge.py", "new_document_version"): (1, _FIXED),
    (_STORE + "knowledge.py", "outdated_extraction_documents"): (1, _COLUMNS),
    (_STORE + "knowledge.py", "documents_missing_images"): (1, _COLUMNS),
    (_STORE + "knowledge.py", "_writable_generation"): (1, _LOCK),
    (_STORE + "mcp_catalog.py", "list"): (1, _FIXED),
    (_STORE + "memory.py", "_scrub_runs"): (1, _FIXED),
    (_STORE + "memory.py", "_lock_conversation"): (1, _LOCK),
    (_STORE + "memory.py", "load_snapshot"): (1, _FIXED),
    (_STORE + "shared_memory.py", "list"): (1, _FIXED),
    (_STORE + "shared_memory.py", "list_records"): (1, _FIXED),
    (_STORE + "shared_memory.py", "_change"): (1, "assignments of column names the module itself chooses; every value is bound"),
    (_STORE + "workflow_checks.py", "_agent_version"): (1, _FIXED),
    ("apps/worker/src/eap_worker/architect_evals.py", "_latest_workflow_version"): (1, _FIXED),
    ("apps/worker/src/eap_worker/architect_evals.py", "_latest_agent_version"): (1, _FIXED),
    ("apps/worker/src/eap_worker/workflow.py", "_stored_usage_row"): (1, _COLUMNS),
}


def _constant(node: ast.expr, names: set[str]) -> bool:
    """A string literal, a name this file only ever binds to constants, or a combination of those."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Name):
        return node.id in names
    if isinstance(node, ast.Attribute):
        return isinstance(node.value, ast.Name) and node.value.id in ("self", "cls") and node.attr in names
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _constant(node.left, names) and _constant(node.right, names)
    if isinstance(node, ast.IfExp):
        return _constant(node.body, names) and _constant(node.orelse, names)
    if isinstance(node, ast.JoinedStr):
        return all(not isinstance(p, ast.FormattedValue) or _constant(p.value, names) for p in node.values)
    return False


def _constant_names(tree: ast.Module) -> set[str]:
    """Names whose every binding in the file is a constant (module, class or local), and imported UPPER_CASE
    names (module constants by convention)."""
    values: dict[str, list[ast.expr | None]] = {}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported |= {a.asname or a.name for a in node.names if (a.asname or a.name).lstrip("_").isupper()}
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    values.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.arg):
            values.setdefault(node.arg, []).append(None)
        elif isinstance(node, (ast.AugAssign, ast.For, ast.comprehension)):
            for target in ast.walk(node.target):
                if isinstance(target, ast.Name):
                    values.setdefault(target.id, []).append(None)
    names = imported
    while True:
        more = {n for n, v in values.items() if n not in names and all(x is not None and _constant(x, names) for x in v)}
        if not more:
            return names
        names |= more


def _built(node: ast.expr, names: set[str]) -> bool:
    if isinstance(node, (ast.JoinedStr, ast.BinOp)):
        return not _constant(node, names)
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format"


class _Finder(ast.NodeVisitor):
    def __init__(self, texts: set[str], constants: set[str]) -> None:
        self.texts, self.constants, self.scope, self.found = texts, constants, ["<module>"], []

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        is_text = (isinstance(func, ast.Name) and func.id in self.texts) or (
            isinstance(func, ast.Attribute) and func.attr == "text"
            and isinstance(func.value, ast.Name) and func.value.id in ("sa", "sqlalchemy")
        )
        if is_text and node.args and _built(node.args[0], self.constants):
            self.found.append(self.scope[-1])
        self.generic_visit(node)


def built_statements(source: str) -> list[str]:
    """The enclosing function of every `text()` call whose SQL is formatted or concatenated."""
    tree = ast.parse(source)
    names = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("sqlalchemy")
        for alias in node.names if alias.name == "text"
    }
    finder = _Finder(names, _constant_names(tree))
    finder.visit(tree)
    return finder.found


def test_the_check_sees_every_way_of_building_a_statement():
    source = (
        "import sqlalchemy as sa\nfrom sqlalchemy import text\nCOLUMNS = 'a, ' 'b'\n"
        "def f(x):\n"
        "    text(f'a {x}'); text('a ' + x); text('a %s' % x); text('a {}'.format(x)); sa.text(f'{x}')\n"
        "    text('a ' 'b'); text('a ' + 'b'); text(x); text('a = :a')\n"
        "    text('a ' + COLUMNS); text(f'{COLUMNS} c')\n"
    )
    assert built_statements(source) == ["f"] * 5


def test_text_statements_are_not_built_from_strings():
    found: Counter[tuple[str, str]] = Counter()
    for pattern in ("apps/*/src", "packages/*/src", "plugins/*/src"):
        for source_root in ROOT.glob(pattern):
            for path in source_root.rglob("*.py"):
                for function in built_statements(path.read_text()):
                    found[(path.relative_to(ROOT).as_posix(), function)] += 1
    assert dict(found) == {where: count for where, (count, _reason) in ALLOWED.items()}
