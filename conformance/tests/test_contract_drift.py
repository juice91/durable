"""The contract documents stay in step with the build they describe (no database, no platform imports).

The runner never imports the platform, so these checks read the platform's files as text or syntax trees.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import yaml

CONFORMANCE = Path(__file__).resolve().parents[1]
REPO = CONFORMANCE.parent
SCHEMAS = REPO / "packages" / "shared-schemas" / "src" / "eap_schemas" / "__init__.py"
CRASH = REPO / "apps" / "worker" / "src" / "eap_worker" / "crash.py"


def run_event_type_literals() -> set[str]:
    """The literals of `RunEventType = Literal[...]`, read with ast (not by importing eap_schemas)."""
    tree = ast.parse(SCHEMAS.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "RunEventType" for t in node.targets):
            return {elt.value for elt in node.value.slice.elts}
    raise AssertionError("RunEventType not found in eap_schemas")


def test_event_types_match_schema():
    listed = set(yaml.safe_load((CONFORMANCE / "event-types.yaml").read_text())["types"])
    actual = run_event_type_literals()
    assert listed == actual, (
        f"event-types.yaml is out of step with RunEventType: missing {sorted(actual - listed)}, "
        f"unknown {sorted(listed - actual)}"
    )


def test_post_end_types_are_listed_types():
    data = yaml.safe_load((CONFORMANCE / "event-types.yaml").read_text())
    assert set(data["post_end"]) <= set(data["types"])


def contract_crash_points() -> list[str]:
    text = (CONFORMANCE / "CONTRACT.md").read_text()
    section = text.split("Required points.", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"^\| `([a-z_]+)` \|", section, flags=re.M)


def test_contract_lists_the_four_crash_points():
    assert contract_crash_points() == ["model_request", "after_tool_call", "workflow_mid_step", "after_mcp_tool_call"]


def test_crash_points_exist():
    crash = CRASH.read_text()
    for point in contract_crash_points():
        assert f'"{point}"' in crash, f"CONTRACT.md lists the crash point {point}, which crash.py does not have"


def test_case_files_import_no_platform_code():
    offenders = []
    for path in sorted(CONFORMANCE.rglob("*.py")):
        if ".venv" in path.parts or "node_modules" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            offenders += [f"{path.relative_to(REPO)}: {name}" for name in names if name.split(".")[0].startswith("eap_")]
    assert offenders == [], f"the conformance suite must not import platform code: {offenders}"
