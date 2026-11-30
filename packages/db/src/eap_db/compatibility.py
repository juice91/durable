"""Which migrations an earlier release can run beside (packages/db/README.md, "Compatible migrations").

During a deploy the API of the previous release serves while the database already has the new schema. A migration
that removes or tightens something that release uses is a contract migration: it declares
`CONTRACT = "why"` and the deploy takes the drain path for it (eap_worker.layout reads the declaration).
`problems` finds the operations that need the declaration. It reads the source: it runs no migration.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

__all__ = ["BASELINE", "VERSIONS_DIR", "contract_reason", "incompatible_operations", "problems"]

VERSIONS_DIR = Path(__file__).resolve().parent / "migrations" / "versions"
# The migrations that existed before the rule: every deploy of them took the API down.
BASELINE = 46
_NUMBERED = re.compile(r"^(\d{4})_")
_BASELINE_UNNUMBERED = frozenset({"c689c50ff203_add_trace_id_and_traceparent_to_runs"})

_REMOVALS = frozenset({"drop_table", "drop_column", "rename_table"})
# Constraints an older writer may violate, unless the table is new in the same migration: call -> its table argument.
_CONSTRAINTS = {
    "create_unique_constraint": "table_name",
    "create_check_constraint": "table_name",
    "create_foreign_key": "source_table",
}
_SQL = re.compile(
    r"\b(DROP\s+(TABLE|COLUMN|VIEW|FUNCTION|TYPE|SCHEMA)|RENAME\s+(TO|COLUMN)|SET\s+NOT\s+NULL|TRUNCATE"
    r"|ALTER\s+COLUMN\s+\S+\s+(SET\s+DATA\s+)?TYPE)\b",
    re.IGNORECASE,
)


def _argument(call: ast.Call, index: int, name: str) -> ast.expr | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return call.args[index] if len(call.args) > index else None


def _text(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _is(node: ast.expr | None, value: object) -> bool:
    return isinstance(node, ast.Constant) and node.value is value


def incompatible_operations(source: str) -> list[str]:
    """What `upgrade` (and the helpers beside it) does that an earlier release may not survive."""
    tree = ast.parse(source)
    roots = [
        node
        for node in tree.body
        if not (isinstance(node, ast.FunctionDef) and node.name == "downgrade")
        and not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
    ]
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.ClassDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    nodes = [node for root in roots for node in ast.walk(root)]
    calls = [
        (node.func.attr, node) for node in nodes if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    ]
    created = {_text(_argument(call, 0, "name")) for name, call in calls if name == "create_table"} - {None}
    found: list[str] = []
    for name, call in calls:
        where = f"line {call.lineno}: {name}"
        if name in _REMOVALS:
            found.append(where)
        elif name == "alter_column":
            keywords = {keyword.arg: keyword.value for keyword in call.keywords}
            if "new_column_name" in keywords or "type_" in keywords or _is(keywords.get("nullable"), False):
                found.append(f"{where} renames, retypes or requires a column")
        elif name == "add_column":
            for column in (a for a in call.args if isinstance(a, ast.Call)):
                keywords = {keyword.arg: keyword.value for keyword in column.keywords}
                if _is(keywords.get("nullable"), False) and "server_default" not in keywords:
                    found.append(f"{where} adds a required column without a server default")
        elif name in _CONSTRAINTS:
            if _text(_argument(call, 1, _CONSTRAINTS[name])) not in created:
                found.append(f"{where} constrains an existing table")
        elif name == "create_index":
            unique = any(k.arg == "unique" and _is(k.value, True) for k in call.keywords)
            if unique and _text(_argument(call, 1, "table_name")) not in created:
                found.append(f"{where} makes an existing table's rows unique")
    for node in nodes:
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            match = _SQL.search(node.value)
            if match:
                found.append(f"line {node.lineno}: SQL {' '.join(match.group(0).split()).upper()}")
    return found


def contract_reason(source: str) -> str | None:
    """The module's `CONTRACT = "..."`, or None."""
    for node in ast.parse(source).body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "CONTRACT" for t in targets):
                return _text(node.value) or ""
    return None


def _before_the_rule(stem: str) -> bool:
    numbered = _NUMBERED.match(stem)
    return stem in _BASELINE_UNNUMBERED or (numbered is not None and int(numbered.group(1)) <= BASELINE)


def problems(versions: Path = VERSIONS_DIR) -> list[str]:
    """One line per new migration that needs a `CONTRACT` declaration, or declares an empty one."""
    found: list[str] = []
    for path in sorted(versions.glob("*.py")):
        if _before_the_rule(path.stem):
            continue
        source = path.read_text(encoding="utf-8")
        reason = contract_reason(source)
        if reason is not None:
            if not reason.strip():
                found.append(f"{path.name}: CONTRACT must say why the previous release cannot run on this schema")
            continue
        operations = incompatible_operations(source)
        if operations:
            found.append(f"{path.name}: {'; '.join(operations)}")
    return found
