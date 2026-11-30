"""eap_worker.layout: the fingerprint follows what a recovered workflow replays, and every change is declared.

No database. The committed record is checked against the sources here as well as in CI.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from eap_worker import layout
from eap_worker.layout import LayoutError, check, compatibility_key, compute

LIBRARIES = {"dbos": "3.5.0"}

FLOW = '''
from dbos import DBOS

from eap_worker import rules
from eap_worker.shapes import Answer

LIMIT = 3


@DBOS.step(name="eap.fetch")
async def fetch(run_id: str) -> Answer:
    return Answer(text=_query(run_id))


def _query(run_id: str) -> str:
    return run_id


@DBOS.step(name="eap.store")
async def store(text: str) -> None:
    pass


@DBOS.workflow(name="eap.demo")
async def demo(run_id: str) -> None:
    """Fetch, then store."""
    answer = await fetch(run_id)
    if rules.keep(answer.text, LIMIT):
        await store(answer.text)
'''
RULES = '''
def keep(text: str, limit: int) -> bool:
    return len(text) < limit
'''
SHAPES = '''
from pydantic import BaseModel


class Answer(BaseModel):
    text: str


class Unrelated(BaseModel):
    text: str
'''


def sources(**changes: str) -> dict[str, str]:
    return {
        "eap_worker.flow": FLOW,
        "eap_worker.rules": RULES,
        "eap_worker.shapes": SHAPES,
        **{f"eap_worker.{name}": source for name, source in changes.items()},
    }


def fingerprint(**changes: str) -> str:
    return compute(sources(**changes), LIBRARIES).fingerprint


BASE = compute(sources(), LIBRARIES)


def test_the_inventory_names_the_workflows_and_steps() -> None:
    assert BASE.workflows == ["eap.demo"]
    assert BASE.steps == ["eap.fetch", "eap.store"]
    assert BASE.patches == []
    assert "eap_worker.rules:keep" in BASE.units


@pytest.mark.parametrize(
    ("module", "old", "new"),
    [
        # another order of the operations
        ("flow", "    answer = await fetch(run_id)\n", "    await store(run_id)\n    answer = await fetch(run_id)\n"),
        # a step renamed, or recording another type
        ("flow", '"eap.store"', '"eap.save"'),
        ("flow", "async def fetch(run_id: str) -> Answer:", "async def fetch(run_id: str) -> dict:"),
        # the shape of a recorded value, in another module
        ("shapes", "class Answer(BaseModel):\n    text: str", "class Answer(BaseModel):\n    text: str\n    n: int"),
        # a helper and a constant that decide which operations run
        ("rules", "len(text) < limit", "len(text) <= limit"),
        ("flow", "LIMIT = 3", "LIMIT = 4"),
        # the workflow's recorded inputs
        ("flow", "async def demo(run_id: str)", "async def demo(run_id: str, tenant: str)"),
    ],
)
def test_a_change_of_what_is_replayed_changes_the_fingerprint(module: str, old: str, new: str) -> None:
    source = sources()[f"eap_worker.{module}"]
    assert old in source
    assert fingerprint(**{module: source.replace(old, new)}) != BASE.fingerprint


@pytest.mark.parametrize(
    ("module", "old", "new"),
    [
        # the body of a step, and a helper only a step calls
        ("flow", "    return Answer(text=_query(run_id))", "    return Answer(text=_query(run_id).strip())"),
        ("flow", "    return run_id\n", "    return run_id.lower()\n"),
        # words and layout
        ("flow", '"""Fetch, then store."""', '"""Read, then write."""'),
        ("flow", "LIMIT = 3\n", "# how much is kept\nLIMIT = 3\n\n\n"),
        # code no workflow reaches
        ("shapes", "class Unrelated(BaseModel):\n    text: str", "class Unrelated(BaseModel):\n    other: int"),
    ],
)
def test_a_change_that_is_not_replayed_keeps_the_fingerprint(module: str, old: str, new: str) -> None:
    source = sources()[f"eap_worker.{module}"]
    assert old in source
    assert fingerprint(**{module: source.replace(old, new)}) == BASE.fingerprint


def test_a_tool_registered_by_decorator_or_statement_is_part_of_the_layout() -> None:
    tools = '''
registry = object()


@registry.tool
def lookup() -> int:
    return 1


def extra() -> int:
    return 2


registry.add(extra)
'''
    flow = FLOW.replace("LIMIT = 3", "from eap_worker.tools import registry\nLIMIT = 3").replace(
        "    answer = await fetch(run_id)", "    registry\n    answer = await fetch(run_id)"
    )
    before = compute(sources(flow=flow, tools=tools), LIBRARIES)
    assert {"eap_worker.tools:lookup", "eap_worker.tools:extra", "eap_worker.tools:<module>"} <= before.units.keys()
    changed = compute(sources(flow=flow, tools=tools.replace("return 2", "return 3")), LIBRARIES)
    assert changed.fingerprint != before.fingerprint


def test_a_library_version_is_part_of_the_layout() -> None:
    assert compute(sources(), {"dbos": "3.7.0"}).fingerprint != BASE.fingerprint


def test_patch_markers_are_listed_and_need_constant_names() -> None:
    patched = FLOW.replace(
        "    answer = await fetch(run_id)\n",
        '    if await DBOS.patch_async(MARKER):\n        await store(run_id)\n    answer = await fetch(run_id)\n',
    ).replace("LIMIT = 3", 'LIMIT = 3\nMARKER = "store-first"')
    assert compute(sources(flow=patched), LIBRARIES).patches == ["store-first"]
    with pytest.raises(LayoutError, match="must be a constant"):
        compute(sources(flow=patched.replace("patch_async(MARKER)", "patch_async(run_id)")), LIBRARIES)
    with pytest.raises(LayoutError, match="letters, digits"):
        compute(sources(flow=patched.replace('"store-first"', '"store first"')), LIBRARIES)


# ---- the check -------------------------------------------------------------------------------------------------------

CHANGED = compute(sources(rules=RULES.replace("<", "<=")), LIBRARIES)
BREAKING = {"kind": "breaking", "reason": "older runs differ"}
COMPATIBLE = {"kind": "compatible", "reason": "a rename"}


def test_a_stale_record_fails() -> None:
    problems = check(CHANGED, BASE.record(), {})
    assert "does not match the sources" in problems[0]
    assert "  changed: eap_worker.rules:keep" in problems


def test_an_unchanged_layout_needs_no_declaration() -> None:
    assert check(BASE, BASE.record(), {}, base=(BASE.record(), [])) == []


def test_an_undeclared_change_fails_against_the_base() -> None:
    problems = check(CHANGED, CHANGED.record(), {"older": BREAKING}, base=(BASE.record(), ["older"]))
    assert "no new DBOS.patch marker or declaration" in problems[0]


@pytest.mark.parametrize("declaration", [BREAKING, COMPATIBLE])
def test_a_new_declaration_passes(declaration: dict[str, str]) -> None:
    assert check(CHANGED, CHANGED.record(), {"new": declaration}, base=(BASE.record(), [])) == []


def test_a_new_patch_marker_passes() -> None:
    patched = compute(
        sources(flow=FLOW.replace("    answer = await", '    DBOS.patch("v2")\n    answer = await')), LIBRARIES
    )
    assert check(patched, patched.record(), {}, base=(BASE.record(), [])) == []
    # A marker the base already had says nothing about this change.
    again = compute(
        sources(
            flow=FLOW.replace("    answer = await", '    DBOS.patch("v2")\n    answer = await'),
            rules=RULES.replace("<", "<="),
        ),
        LIBRARIES,
    )
    assert check(again, again.record(), {}, base=(patched.record(), []))


def test_the_compatibility_key_changes_with_breaking_changes_and_contract_migrations_only() -> None:
    key = compatibility_key({}, [])
    assert compatibility_key({"a": COMPATIBLE}, []) == key
    assert compatibility_key({"a": BREAKING}, []) != key
    assert compatibility_key({}, ["0050_drop"]) != key


def test_contract_migrations_are_read_from_the_declarations(tmp_path: Path) -> None:
    (tmp_path / "0050_drop.py").write_text('CONTRACT = "unused"\n')
    (tmp_path / "0051_add.py").write_text('revision = "0051"\n')
    assert layout.contract_migrations(tmp_path) == ["0050_drop"]


@pytest.mark.parametrize(
    "content", ["[]", '{"kind": "maybe", "reason": "x"}', '{"kind": "breaking", "reason": " "}', "{"]
)
def test_a_malformed_declaration_is_refused(tmp_path: Path, content: str) -> None:
    (tmp_path / "bad-one.json").write_text(content)
    with pytest.raises(LayoutError):
        layout.declarations(tmp_path)


# ---- the command, in a repository of its own ---------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = {"sources": sources()}
    record = tmp_path / "pkg" / "workflow_layout.json"
    record.parent.mkdir()
    monkeypatch.setattr(layout, "RECORD_PATH", record)
    monkeypatch.setattr(layout, "CHANGES_DIR", record.parent / "workflow_layout_changes")
    monkeypatch.setattr(layout, "compute", lambda: compute(state["sources"], LIBRARIES))
    monkeypatch.setattr(layout, "contract_migrations", lambda: [])
    monkeypatch.setattr(layout, "declarations", _declarations_of(record.parent / "workflow_layout_changes"))
    original = layout.base_state
    monkeypatch.setattr(
        layout, "base_state", lambda ref: original(ref, record, record.parent / "workflow_layout_changes")
    )

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
            cwd=tmp_path, check=True, capture_output=True,
        )

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "empty")
    return state, git


def _declarations_of(changes: Path):
    original = layout.declarations
    return lambda: original(changes)


def test_the_command_writes_checks_and_prints_the_layout(repo, capsys: pytest.CaptureFixture[str]) -> None:
    state, git = repo
    assert layout.main(["--write"]) == 0
    # The base predates the record: nothing to compare with.
    assert layout.main(["--check", "--base", "main"]) == 0
    git("add", "-A")
    git("commit", "-q", "-m", "record")
    capsys.readouterr()
    assert layout.main([]) == 0
    first = capsys.readouterr().out.strip()
    key = compatibility_key({}, [])
    assert first == f"compat={key} fingerprint={BASE.fingerprint} patches= contracts= overlap=1"

    state["sources"] = sources(rules=RULES.replace("<", "<="))
    assert layout.main([]) == 1  # a build whose sources differ from its record has no identity
    assert layout.main(["--write"]) == 0
    assert layout.main(["--check", "--base", "main"]) == 1
    assert "--breaking <name>" in capsys.readouterr().err
    assert layout.main(["--write", "--breaking", "keep-limit", "--reason", "the limit is inclusive"]) == 0
    assert layout.main(["--check", "--base", "main"]) == 0
    capsys.readouterr()
    assert layout.main([]) == 0
    assert f"compat={compatibility_key({'keep-limit': BREAKING}, [])}" in capsys.readouterr().out
    # A declaration is never overwritten.
    assert layout.main(["--write", "--breaking", "keep-limit", "--reason", "again"]) == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["--breaking", "a-name", "--reason", "x"],  # without --write
        ["--write", "--breaking", "a-name"],  # without a reason
        ["--write", "--compatible", "../escape", "--reason", "x"],
        ["--write", "--breaking", "a-name", "--compatible", "b-name", "--reason", "x"],
    ],
)
def test_a_declaration_needs_a_name_and_a_reason(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        layout.main(argv)


# ---- this tree --------------------------------------------------------------------------------------------------------


def test_the_committed_record_matches_this_tree() -> None:
    current = compute()
    record = json.loads(layout.RECORD_PATH.read_text())
    assert check(current, record, layout.declarations()) == [], "run: uv run python -m eap_worker.layout --write"
    assert {"eap.agent_run", "eap.workflow_run", "eap.kb_ingest"} <= set(current.workflows)
    assert {"eap.start_run", "eap.finish_run"} <= set(current.steps)


def test_a_checkout_that_is_not_installed_records_the_same_layout(tmp_path: Path) -> None:
    """The public export rewrites the record from its own tree (`--write --tree`)."""
    root = Path(__file__).resolve().parents[3]
    assert compute(layout.tree_sources(root)).fingerprint == compute().fingerprint
    for package in layout.PACKAGES:
        source = next(root.glob(f"*/*/src/{package}"))
        shutil.copytree(source, tmp_path / source.relative_to(root), ignore=shutil.ignore_patterns("__pycache__"))
    record = tmp_path / "apps/worker/src/eap_worker/workflow_layout.json"
    expected = json.loads(record.read_text())
    record.write_text(json.dumps({**expected, "units": {}}))
    script = tmp_path / "apps/worker/src/eap_worker/layout.py"
    done = subprocess.run(
        [sys.executable, "-I", str(script), "--write", "--tree", str(tmp_path)],
        capture_output=True, text=True, check=False, timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(record.read_text()) == expected


def test_the_packages_left_out_of_the_fingerprint_make_no_dbos_operation() -> None:
    """The walk follows only layout.PACKAGES. A package of the worker that called DBOS would escape it."""
    root = Path(__file__).resolve().parents[3]
    worker = (root / "apps/worker/pyproject.toml").read_text()
    declared = {f"eap_{name.replace('-', '_')}" for name in re.findall(r'^\s*"eap-([a-z-]+)",', worker, re.MULTILINE)}
    # eap_agent_runtime installs as eap_runtime; eap_api is a test dependency and eap_db holds only migrations.
    imported = declared - {"eap_agent_runtime", "eap_api", "eap_db"} | {"eap_runtime"}
    assert "eap_run_store" in imported
    for package in sorted(imported - set(layout.PACKAGES)):
        spec = importlib.util.find_spec(package)
        assert spec is not None and spec.submodule_search_locations, package
        for path in Path(next(iter(spec.submodule_search_locations))).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                names = (
                    [a.name for a in node.names] if isinstance(node, ast.Import)
                    else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                )
                assert not [n for n in names if n.split(".")[0] == "dbos"], f"{path} imports dbos"


def test_the_settings_registry_is_not_part_of_the_layout() -> None:
    """Settings are read from the environment when the process runs, never replayed: editing a declaration (a
    description, a new setting) must not ask for a layout declaration. A value workflow code falls back to stays a
    literal of the worker (eap_worker.config.WORKFLOW_LOOP_LIMIT_DEFAULTS), which the layout does see."""
    flow = FLOW.replace(
        "from eap_worker.shapes import Answer\n",
        "from eap_worker.shapes import Answer\nfrom eap_schemas import settings as platform_settings\n",
    ).replace("keep(answer.text, LIMIT)", 'keep(answer.text, platform_settings.get("EAP_X"))')
    registry = "def get(name):\n    return 1\n"

    def layout_with(source: str):
        return compute(
            {**sources(flow=flow), "eap_schemas": "", "eap_schemas.settings": source,
             "eap_schemas.settings.catalog": "SETTINGS = ()\n"},
            LIBRARIES,
        )

    assert layout_with(registry).fingerprint == layout_with(registry.replace("1", "2")).fingerprint
    assert not any(unit.startswith("eap_schemas.settings") for unit in layout_with(registry).units)
