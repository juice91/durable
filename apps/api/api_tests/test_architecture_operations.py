"""Architecture rules of the operation registry (design: "Studio operations as cards", sections 4.2 and 4.4).

An entry describes an operation and calls the service its route calls; it decides nothing about who may do it and
never changes anything by itself. Four rules keep that true as entries are added:

- only the executor calls an entry's `execute` (it runs after the approval rules, in the approver's request);
- an entry is built with an `Access` (an `OperationContext` cannot exist without one) and reaches stores and SQL only
  through the services it is given;
- every registered operation has a row in the design's inventory (section 3), so nothing is offered that was not classified;
- phase 1 registers no tier 3 operation and no operation with an input field.

Like the `app.state` rule, the checks parse the sources, so a mention in a docstring or a comment is fine.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from pydantic import BaseModel

import eap_api
from eap_api.services import operations
from eap_api.services.operations.registry import OPERATIONS, Facts, OperationContext, Outcome, Registry, Services
from eap_schemas.operations import InputField

SRC = Path(eap_api.__file__).parent
OPERATIONS_DIR = SRC / "services" / "operations"
SPEC = Path(__file__).resolve().parents[3] / "docs" / "superpowers" / "specs" / "2026-12-09-studio-operations-as-cards-design.md"

# The one module that may call `execute` on an operation.
EXECUTE_CALLERS: set[tuple[str, ...]] = {("services", "operations", "executor.py")}
# The modules of the package that are not entries: the machinery around them.
NOT_ENTRIES = {"__init__", "registry", "card", "service", "executor", "files"}
FORBIDDEN_IN_AN_ENTRY = ("eap_run_store", "sqlalchemy", "fastapi", "starlette", "eap_api.routes", "eap_api.deps", "eap_api.service_deps")


def execute_calls(source: str) -> list[int]:
    """Line numbers of every call of an operation's `execute`: `<expr>.execute(ctx, actor, args, inputs)`. A database
    session's `execute(statement[, params])` takes one or two arguments and is not one."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "execute":
            first = node.args[0] if node.args else None
            if len(node.args) >= 3 or (isinstance(first, ast.Name) and first.id in {"ctx", "context"}):
                lines.append(node.lineno)
    return lines


def imported_modules(source: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module)
    return found


def test_only_the_executor_calls_execute():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC)
        if relative.parts in EXECUTE_CALLERS:
            continue
        offenders += [f"{relative}:{line}" for line in execute_calls(path.read_text())]
    assert not offenders, "an operation's execute is called outside the executor: " + ", ".join(offenders)


def test_the_execute_detector_catches_a_call_and_ignores_sql():
    assert execute_calls("def f(op):\n    return op.execute(ctx, actor, args, {})\n") == [2]
    assert execute_calls("def f(entry):\n    return entry.execute(ctx, 'u', args)\n") == [2]
    assert execute_calls("def f(session):\n    session.execute(statement)\n    conn.execute(text('x'), {'a': 1})\n") == []
    assert execute_calls('"""op.execute(ctx, a, b, c)"""\n# op.execute(ctx, a, b, c)\n') == []


def test_an_operation_context_cannot_be_built_without_an_access_or_with_a_foreign_one():
    with pytest.raises(TypeError):
        OperationContext(tenant_id="t", services=Services(None, {}))  # type: ignore[call-arg]
    mine, theirs = object(), object()
    with pytest.raises(ValueError):
        OperationContext(access=mine, tenant_id="t", services=Services(theirs, {}))  # type: ignore[arg-type]
    OperationContext(access=mine, tenant_id="t", services=Services(mine, {}))  # type: ignore[arg-type]


def test_a_service_without_a_factory_is_not_built():
    services = Services(object(), {})  # type: ignore[arg-type]
    with pytest.raises(RuntimeError):
        services.run_cancel()


def test_no_entry_imports_a_store_or_a_web_framework():
    offenders = []
    for path in sorted(OPERATIONS_DIR.glob("*.py")):
        if path.stem in NOT_ENTRIES:
            continue
        for module in imported_modules(path.read_text()):
            if any(module == bad or module.startswith(bad + ".") for bad in FORBIDDEN_IN_AN_ENTRY):
                offenders.append(f"{path.name}: {module}")
    assert not offenders, "an operation entry reaches a store, SQL or the web layer directly: " + ", ".join(offenders)


def test_the_import_detector_sees_every_form():
    assert imported_modules("import sqlalchemy\nfrom eap_run_store import X\nfrom . import y\nimport os.path\n") == {
        "sqlalchemy", "eap_run_store", "os.path"}


def inventory_ids() -> set[str]:
    """Every operation id the design's inventory (section 3) names: a table's first column, or an id in code ticks."""
    text = SPEC.read_text()
    section = text[text.index("## 3. Inventory and classification"):text.index("## 4. One mechanism")]
    first_column = set(re.findall(r"^\|\s*`?([a-z_]+(?:\.[a-z_*]+)+)`?\s*\|", section, flags=re.MULTILINE))
    ticked = set(re.findall(r"`([a-z_]+(?:\.[a-z_]+)+)`", section))
    return first_column | ticked


def test_every_registered_entry_has_a_row_in_the_inventory():
    assert operations.OPERATIONS is OPERATIONS and "run.cancel" in OPERATIONS.ids()
    missing = [op_id for op_id in OPERATIONS.ids() if op_id not in inventory_ids()]
    assert not missing, f"registered but not in the design's inventory (section 3): {missing}"


def test_the_inventory_reader_finds_the_rows_of_the_design():
    ids = inventory_ids()
    assert {"agent.publish", "run.cancel", "workflow.create"} <= ids


class _Args(BaseModel):
    pass


def _field(name: str, kind: str = "text") -> InputField:
    return InputField(name=name, kind=kind, label=name)  # type: ignore[arg-type]


class _Entry:
    id = "guard.entry"
    tier = 2
    summary = "A guard entry"
    args = _Args
    inputs: tuple = ()
    self_only = False

    def describe(self, ctx, args):
        return Facts(title="t", target=None, undo="u")  # type: ignore[arg-type]

    def subject(self, ctx, args):
        return {}

    def authorize(self, ctx, args):
        return None

    def execute(self, ctx, actor, args, inputs):
        return Outcome("succeeded", None, None)


# The tier 3 entries, decided here: a new one is added to this set on purpose, with the review that goes with it (the
# interactive-person walk in `test_tier3_person.py` and the leak tests cover every tier 3 entry the registry holds).
TIER_3_ENTRIES = {"mcp_server.connect", "mcp_server.install", "secret.delete", "webhook.enable", "webhook.update"}


def test_the_tier_3_entries_are_the_ones_decided_here():
    found = set()
    for op_id in OPERATIONS.ids():
        entry = OPERATIONS.get(op_id)
        assert entry is not None and entry.tier in (1, 2, 3), op_id
        if entry.tier == 3:
            found.add(op_id)
            assert [f.kind for f in entry.inputs].count("confirm_name") == 1, op_id
    assert found == TIER_3_ENTRIES


def test_the_registry_refuses_duplicates_and_badly_declared_inputs():
    registry = Registry()
    entry = _Entry()
    registry.register(entry)
    with pytest.raises(ValueError, match="already registered"):
        registry.register(entry)
    # A tier 3 entry declares exactly one confirm_name field.
    tier3 = _Entry()
    tier3.id, tier3.tier = "guard.three", 3  # type: ignore[assignment]
    with pytest.raises(ValueError, match="confirm_name"):
        registry.register(tier3)
    two_confirms = _Entry()
    two_confirms.id, two_confirms.tier = "guard.two", 3  # type: ignore[assignment]
    two_confirms.inputs = (_field("a", "confirm_name"), _field("b", "confirm_name"))
    with pytest.raises(ValueError, match="confirm_name"):
        registry.register(two_confirms)
    twice = _Entry()
    twice.id = "guard.twice"
    twice.inputs = (_field("a"), _field("a"))
    with pytest.raises(ValueError, match="listed twice"):
        registry.register(twice)
    wide = _Entry()
    wide.id = "guard.wide"
    wide.inputs = tuple(_field(f"f{i}") for i in range(9))
    with pytest.raises(ValueError, match="at most 8 input fields"):
        registry.register(wide)
    # A tier 3 entry with its one confirm_name field, and a tier 2 one with a field, are accepted.
    ok3 = _Entry()
    ok3.id, ok3.tier, ok3.inputs = "guard.ok3", 3, (_field("name", "confirm_name"),)  # type: ignore[assignment]
    registry.register(ok3)
    ok2 = _Entry()
    ok2.id, ok2.inputs = "guard.ok2", (_field("note"),)  # type: ignore[assignment]
    registry.register(ok2)
    assert registry.ids() == ["guard.entry", "guard.ok2", "guard.ok3"]


def test_every_approval_service_is_built_with_an_executor():
    """An approval service without an executor would approve an operation card with none of its rules: every place that
    builds one says what it approves operation cards with (`executor=`)."""
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "ApprovalService":
                if not any(k.arg == "executor" for k in node.keywords):
                    offenders.append(f"{path.relative_to(SRC)}:{node.lineno}")
    assert not offenders, "ApprovalService is built without an executor: " + ", ".join(offenders)
