#!/usr/bin/env python3
"""Keep the settings registry (eap_schemas.settings), the code and the configuration docs in step.

    uv run python scripts/ci/settings_registry.py --write   regenerate the docs, drop stale names from the list
    uv run python scripts/ci/settings_registry.py --check   fail on any drift (CI runs it; no database needed)

`--check` fails when: the generated settings table of docs/configuration.md or docs/configuration-tuning.md differs
from the registry; the code names an `EAP_*` variable that is neither declared nor in
scripts/ci/settings-undeclared.txt; that list holds a name the code no longer reads or the registry now declares; the
list has a name the base commit's list does not (it may only shrink); or the code composes a variable name.

A variable is "read in code" when a source file of apps/, packages/ or plugins/ holds its name as a string literal: that
covers `os.environ.get("EAP_X")`, `os.getenv`, a name kept in a constant and a name passed to a helper, which a search
for `os.environ` alone would miss."""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from eap_schemas import settings

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASE = "origin/main"
CONFIGURATION = "docs/configuration.md"
TUNING = "docs/configuration-tuning.md"
UNDECLARED = "scripts/ci/settings-undeclared.txt"
BEGIN = "<!-- generated:deployment-settings:begin (scripts/ci/settings_registry.py --write; do not edit) -->"
END = "<!-- generated:deployment-settings:end -->"
SOURCES = ("apps/*/src", "packages/*/src", "plugins/*/src")
# `<prefix>` of a pool whose three variables are built from it (eap_run_store.pools).
POOL_SUFFIX = "_POOL_SIZE"
_NAME = re.compile(r"EAP_[A-Z0-9_]+")
_READERS = {"api": "API", "worker": "worker", "migrate": "migrations", "cli": "command line", "studio": "Studio",
            "compose": "Compose"}


# --------------------------------------------------------------------------- the code


def scan(root: Path) -> tuple[dict[str, str], list[str]]:
    """({name: where it first appears}, problems) of every `EAP_*` string literal in the sources."""
    names: dict[str, str] = {}
    problems: list[str] = []
    for pattern in SOURCES:
        for path in sorted(root.glob(f"{pattern}/**/*.py")):
            relative = path.relative_to(root).as_posix()
            if "/eap_schemas/settings/" in relative:
                continue  # the declarations themselves
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=relative)):
                where = f"{relative}:{getattr(node, 'lineno', 0)}"
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and _NAME.fullmatch(node.value):
                    names.setdefault(node.value, where)
                elif isinstance(node, ast.JoinedStr) and node.values:
                    head = node.values[0]
                    if isinstance(head, ast.Constant) and re.fullmatch(r"EAP_[A-Z0-9_]*", str(head.value)):
                        problems.append(f"{where}: a variable name is composed from {head.value!r}: write it out")
    return names, problems


def _declared(name: str) -> bool:
    known = settings.names()
    return name in known or f"{name}{POOL_SUFFIX}" in known


def name_problems(read: Mapping[str, str], *, allowed: Sequence[str], base: Sequence[str] | None) -> list[str]:
    """What is wrong between the names the code reads, the registry and the list of undeclared names (`base`: the list
    of the commit compared with, None when it has none)."""
    problems = [
        f"{name} ({where}) is not declared: declare it in packages/shared-schemas/src/eap_schemas/settings/catalog.py"
        for name, where in sorted(read.items()) if not _declared(name) and name not in allowed
    ]
    for name in sorted(set(allowed)):
        if _declared(name) or name not in read:
            why = "is declared now" if _declared(name) else "is no longer read"
            problems.append(f"{name} {why}: remove it from {UNDECLARED} (--write does)")
        elif base is not None and name not in base:
            problems.append(f"{name} was added to {UNDECLARED}, which may only shrink: declare it instead")
    return problems


def variables(read: Mapping[str, str]) -> set[str]:
    """The variables behind the names the code holds: a pool prefix stands for its declared variables."""
    found: set[str] = set()
    for name in read:
        pool = [n for n in settings.names() if n.startswith(f"{name}_")] if f"{name}{POOL_SUFFIX}" in settings.names() else []
        found.update(pool or [name])
    return found


def shrunk(read: Mapping[str, str], allowed: Sequence[str]) -> list[str]:
    return sorted({name for name in allowed if name in read and not _declared(name)})


def listed(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]


# --------------------------------------------------------------------------- the docs


def _default(setting: settings.Setting) -> str:
    if setting.default_note is not None:
        return setting.default_note
    value = setting.default
    if value is None:
        return "unset"
    if isinstance(value, bool):
        value = "on" if value else "off"
    elif isinstance(value, float) and value.is_integer():
        value = int(value)
    return f"`{value}`"


def _table(rows: Iterable[settings.Setting], *, with_rule: bool) -> list[str]:
    columns = ["Variable", "Read by", "Default", *(["Value"] if with_rule else []), "Purpose"]
    lines = [f"| {' | '.join(columns)} |", f"|{' --- |' * len(columns)}"]
    for s in rows:
        cells = [
            f"`{s.name}`",
            ", ".join(_READERS[p] for p in s.processes),
            _default(s),
            *([settings.rule(s)] if with_rule else []),
            f"{s.description} **Secret.**" if s.secret else s.description,
        ]
        lines.append(f"| {' | '.join(cells)} |")
    return lines


def _sections(tier: str, level: str, *, with_rule: bool) -> list[str]:
    chosen = [s for s in settings.SETTINGS if s.tier == tier]
    lines: list[str] = []
    for section in dict.fromkeys(s.section for s in chosen):
        rows = [s for s in chosen if s.section == section]
        lines += [f"{level} {section}", "", *_table(rows, with_rule=with_rule), ""]
    return lines


def deployment_table() -> str:
    """The generated block of docs/configuration.md, markers included."""
    return "\n".join([BEGIN, "", *_sections("deploy", "###", with_rule=False), END])


def tuning_reference() -> str:
    """The whole of docs/configuration-tuning.md."""
    return "\n".join([
        "# Tuning settings",
        "",
        "<!-- Generated by scripts/ci/settings_registry.py --write from eap_schemas.settings. Do not edit. -->",
        "",
        "Internal knobs with safe defaults, and the settings of development and tests. An operator's settings are in",
        "[Configuration](configuration.md#deployment-settings). An unset or blank variable means the default; a value",
        "outside the rule stops the API or the worker at start.",
        "",
        "This lists the settings declared in the registry. Variables the code reads that are not declared yet are in",
        f"`{UNDECLARED}`.",
        "",
        "## Tuning",
        "",
        *_sections("tuning", "###", with_rule=True),
        "## Development and tests only",
        "",
        *_sections("dev", "###", with_rule=True),
    ])


def replace_block(text: str, block: str) -> str | None:
    """`text` with the generated block replaced; None when the markers are missing."""
    start, end = text.find(BEGIN), text.find(END)
    if start < 0 or end < start:
        return None
    return text[:start] + block + text[end + len(END):]


def doc_problems(configuration: str, tuning: str) -> list[str]:
    problems = []
    fresh = replace_block(configuration, deployment_table())
    if fresh is None:
        problems.append(f"{CONFIGURATION} lacks the markers of the generated deployment settings")
    elif fresh != configuration:
        problems.append(f"{CONFIGURATION} is stale: run `uv run python scripts/ci/settings_registry.py --write`")
    if tuning != tuning_reference():
        problems.append(f"{TUNING} is stale: run `uv run python scripts/ci/settings_registry.py --write`")
    return problems


# --------------------------------------------------------------------------- command line


def _git_show(ref: str, path: str) -> str | None:
    try:
        done = subprocess.run(["git", "-C", str(ROOT), "show", f"{ref}:{path}"], capture_output=True, text=True, check=False)
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def _read(path: str) -> str:
    file = ROOT / path
    return file.read_text(encoding="utf-8") if file.is_file() else ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="regenerate the docs and shrink the undeclared list")
    mode.add_argument("--check", action="store_true", help="fail on any drift")
    parser.add_argument("--base", default=DEFAULT_BASE,
                        help=f"git ref whose undeclared list this one may only shrink (default {DEFAULT_BASE})")
    args = parser.parse_args(argv)

    read, problems = scan(ROOT)
    allowed = listed(_read(UNDECLARED))
    if args.write:
        configuration = replace_block(_read(CONFIGURATION), deployment_table())
        if configuration is not None:
            (ROOT / CONFIGURATION).write_text(configuration, encoding="utf-8")
        (ROOT / TUNING).write_text(tuning_reference(), encoding="utf-8")
        header = [line for line in _read(UNDECLARED).splitlines() if line.startswith("#")]
        allowed = shrunk(read, allowed)
        (ROOT / UNDECLARED).write_text("\n".join([*header, *allowed]) + "\n", encoding="utf-8")

    base_text = _git_show(args.base, UNDECLARED)
    problems += doc_problems(_read(CONFIGURATION), _read(TUNING))
    problems += name_problems(read, allowed=allowed, base=None if base_text is None else listed(base_text))
    for problem in problems:
        print(problem, file=sys.stderr)
    tiers = {tier: sum(s.tier == tier for s in settings.SETTINGS) for tier in settings.TIERS}
    print(
        f"{len(variables(read))} EAP_* variables read in the code; {len(settings.SETTINGS)} settings declared "
        f"({', '.join(f'{count} {tier}' for tier, count in tiers.items())}); {len(allowed)} variables undeclared"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
