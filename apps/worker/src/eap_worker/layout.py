"""The workflow layout of this build: what a recovered DBOS workflow replays, as a fingerprint.

DBOS recovers a workflow by running its code again and handing it the recorded results step by step. A
new build can take over an in-flight workflow only if it asks for the same operations in the same
order and can read what the old build recorded. A deploy uses that to choose between pausing the runs
for the migration (they resume on the new workers) and waiting for them to finish first
(apps/worker/README.md, "Changing a workflow").

The fingerprint is computed from the installed sources (no import, no database):

- every `@DBOS.workflow` function and, transitively, every first-party definition it refers to
  (helpers, capabilities, tools, models, constants), compared as syntax trees without docstrings;
- of a `@DBOS.step`, only its name and recorded result type: a step's body does not replay;
- the versions of the libraries that decide the operations or read the recordings (`LIBRARIES`).

A static view cannot see everything (a value built inside a step and read by workflow code, a name
looked up as a string), so it errs towards reporting a change, and each change must be declared
(`--write`, see `_USAGE`). What it reports is checked in CI against the committed record:

- `workflow_layout.json`: the units of this build, updated by `--write`;
- `workflow_layout_changes/<name>.json`: one file per declared change that has no `DBOS.patch` marker.
  A `breaking` declaration, like a database migration that declares `CONTRACT`, changes the
  compatibility key: a deploy across such a change does not resume the runs of the old build.

Two builds with the same compatibility key can recover each other's workflows going forward. This
module imports the standard library only.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.metadata
import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "LIBRARIES",
    "PACKAGES",
    "Layout",
    "check",
    "compatibility_key",
    "compute",
    "contract_migrations",
    "main",
]

# The packages whose definitions decide what a workflow replays: the workflows themselves and the packages that hold
# what they interpret (specs, workflow definitions, processor chains) or record. The other packages the worker imports
# (stores, secrets, telemetry, ...) make no DBOS call (a test holds them to it), and following references into them
# would report every change of a query.
PACKAGES = ("eap_worker", "eap_runtime", "eap_schemas", "eap_processors", "eap_kb_sources")
ROOT_PACKAGE = "eap_worker"
# The settings registry reads the environment of the running process; nothing of it is replayed, and following it would
# turn every edit of a declaration into a layout change.
ENVIRONMENT_PACKAGE = "eap_schemas.settings"
# DBOS records and replays the operations; Pydantic AI's agent loop decides which ones an agent run
# makes; the recorded results are pickled Pydantic and Pydantic AI objects.
LIBRARIES = ("dbos", "pydantic", "pydantic-ai-slim", "pydantic-graph")
PATCH_CALLS = frozenset({"patch", "patch_async", "deprecate_patch", "deprecate_patch_async"})
DECLARATION_KINDS = ("breaking", "compatible")

_PACKAGE_DIR = Path(__file__).resolve().parent
RECORD_PATH = _PACKAGE_DIR / "workflow_layout.json"
CHANGES_DIR = _PACKAGE_DIR / "workflow_layout_changes"
_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{2,79}$")
_PATCH_NAME = re.compile(r"^[A-Za-z0-9._-]+$")

_USAGE = """\
The workflow layout changed. In-flight workflows are recovered by the new build, so say which of these
is true (docs: apps/worker/README.md, "Changing a workflow"):

  1. The change is behind a patch marker, `if DBOS.patch("name"):`, so older runs keep their steps:
       uv run python -m eap_worker.layout --write
  2. The change cannot alter any recorded operation or recorded value (a refactor, a log line):
       uv run python -m eap_worker.layout --write --compatible <name> --reason "why"
  3. Older runs cannot be recovered by this build (the deploy then waits for them first):
       uv run python -m eap_worker.layout --write --breaking <name> --reason "why"
"""


class LayoutError(Exception):
    """The layout cannot be computed or the record cannot be used."""


# ---- sources -----------------------------------------------------------------------------------------------------------


def installed_sources(packages: Iterable[str] = PACKAGES) -> dict[str, str]:
    """Module name -> source of every module of the installed `packages`."""
    sources: dict[str, str] = {}
    for package in packages:
        spec = importlib.util.find_spec(package)
        if spec is None or not spec.submodule_search_locations:
            raise LayoutError(f"the package {package} is not installed")
        sources.update(_modules(package, Path(next(iter(spec.submodule_search_locations)))))
    return sources


def _modules(package: str, root: Path) -> dict[str, str]:
    return {
        ".".join((package, *path.relative_to(root).with_suffix("").parts)).removesuffix(".__init__"): path.read_text(
            encoding="utf-8"
        )
        for path in sorted(root.rglob("*.py"))
    }


def tree_sources(root: Path, packages: Iterable[str] = PACKAGES) -> dict[str, str]:
    """The same from a checkout that is not installed."""
    sources: dict[str, str] = {}
    for package in packages:
        found = sorted(root.glob(f"*/*/src/{package}"))
        if len(found) != 1:
            raise LayoutError(f"the tree {root} does not hold exactly one package {package}")
        sources.update(_modules(package, found[0]))
    return sources


def installed_libraries(names: Iterable[str] = LIBRARIES) -> dict[str, str]:
    return {name: importlib.metadata.version(name) for name in names}


# ---- parsing -----------------------------------------------------------------------------------------------------------


@dataclass
class _Definition:
    nodes: list[ast.stmt] = field(default_factory=list)


@dataclass
class _Module:
    name: str
    definitions: dict[str, _Definition] = field(default_factory=dict)
    # local name -> (module, attribute) for `from m import a`, or (module, None) for `import m as x`
    imports: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    # module-level statements that define no name (registrations, attribute assignments)
    statements: list[ast.stmt] = field(default_factory=list)


def _parse(name: str, source: str, is_package: bool) -> _Module:
    module = _Module(name)
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise LayoutError(f"{name} does not parse: {exc.msg} (line {exc.lineno})") from None
    package = name if is_package else name.rpartition(".")[0]
    # Imports anywhere in the module (function-local ones too) resolve names in all of it.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    module.imports[alias.asname] = (alias.name, None)
                else:
                    head = alias.name.partition(".")[0]
                    module.imports[head] = (head, None)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join([*parent, *([base] if base else [])])
            for alias in node.names:
                module.imports[alias.asname or alias.name] = (base, alias.name)
    for statement in _top_level(tree.body):
        names = _bound_names(statement)
        if names:
            for bound in names:
                module.definitions.setdefault(bound, _Definition()).nodes.append(statement)
        elif not isinstance(statement, (ast.Import, ast.ImportFrom)) and not _is_docstring(statement):
            module.statements.append(statement)
    return module


def _top_level(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Module-level statements, looking inside `if`/`try`/`with` blocks."""
    for statement in body:
        if isinstance(statement, (ast.If, ast.Try, ast.With)):
            for part in ("body", "orelse", "finalbody"):
                yield from _top_level(getattr(statement, part, []))
            for handler in getattr(statement, "handlers", []):
                yield from _top_level(handler.body)
        else:
            yield statement


def _bound_names(statement: ast.stmt) -> list[str]:
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [statement.name]
    if isinstance(statement, ast.Assign):
        targets = statement.targets
    elif isinstance(statement, (ast.AnnAssign, ast.AugAssign, ast.TypeAlias)):
        targets = [statement.name if isinstance(statement, ast.TypeAlias) else statement.target]
    else:
        return []
    return [n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)]


def _is_docstring(statement: ast.stmt) -> bool:
    return isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant) and isinstance(
        statement.value.value, str
    )


def _dbos_decorator(node: ast.stmt, kind: str) -> ast.Call | ast.expr | None:
    """The `@DBOS.<kind>` decorator of a function, if it has one."""
    for decorator in getattr(node, "decorator_list", []):
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Attribute) and target.attr == kind and _dotted(target.value) == "DBOS":
            return decorator
    return None


def _dotted(node: ast.expr) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return ".".join([node.id, *reversed(parts)])


def _normalized(node: object) -> str:
    """A syntax tree as text: no positions, no docstrings, no empty fields."""
    if isinstance(node, ast.AST):
        fields = []
        for name, value in ast.iter_fields(node):
            if name == "body" and isinstance(value, list):
                value = [s for s in value if not _is_docstring(s)]
            if value is None or value == [] or name == "type_comment":
                continue
            fields.append(f"{name}={_normalized(value)}")
        return f"{type(node).__name__}({','.join(fields)})"
    if isinstance(node, list):
        return "[" + ",".join(_normalized(item) for item in node) + "]"
    return repr(node)


def _hash(text: str, length: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


# ---- the reference walk ------------------------------------------------------------------------------------------------


class _Program:
    def __init__(self, sources: Mapping[str, str]) -> None:
        packages = {name.rpartition(".")[0] for name in sources}
        self.modules = {name: _parse(name, source, name in packages) for name, source in sources.items()}

    def resolve(self, module: str, name: str, seen: frozenset[tuple[str, str]] = frozenset()) -> tuple[str, str] | None:
        """The (module, definition) a name of `module` stands for, following re-exports."""
        found = self.modules.get(module)
        if found is None or (module, name) in seen:
            return None
        if name in found.definitions:
            return module, name
        imported = found.imports.get(name)
        if imported is None:
            return None
        target, attribute = imported
        if attribute is None:
            return None
        return self.resolve(target, attribute, seen | {(module, name)})

    def module_of(self, module: str, dotted: str) -> tuple[str, list[str]] | None:
        """For `a.b.c` used in `module`: the first-party module it starts with and what follows."""
        head, *rest = dotted.split(".")
        imported = self.modules[module].imports.get(head)
        if imported is None:
            return None
        target, attribute = imported
        if attribute is not None:
            target = f"{target}.{attribute}"
        if target not in self.modules:
            return None
        while rest and f"{target}.{rest[0]}" in self.modules:
            target = f"{target}.{rest.pop(0)}"
        return target, rest

    def references(self, module: str, nodes: Iterable[ast.AST]) -> set[tuple[str, str]]:
        found: set[tuple[str, str]] = set()
        for root in nodes:
            for node in ast.walk(root):
                if isinstance(node, ast.Name):
                    target = self.resolve(module, node.id)
                    if target is not None:
                        found.add(target)
                elif isinstance(node, ast.Attribute):
                    dotted = _dotted(node)
                    at = self.module_of(module, dotted) if dotted else None
                    if at is not None and at[1]:
                        target = self.resolve(at[0], at[1][0])
                        if target is not None:
                            found.add(target)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.isidentifier():
                    # A forward reference in an annotation, e.g. "RunDeps".
                    if node.value[:1].isupper():
                        target = self.resolve(module, node.value)
                        if target is not None:
                            found.add(target)
        return found

    def constant(self, module: str, node: ast.expr) -> str | None:
        """The string a constant expression stands for (a literal or a module-level name of one)."""
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None
        dotted = _dotted(node)
        if dotted is None:
            return None
        if "." in dotted:
            at = self.module_of(module, dotted)
            if at is None or len(at[1]) != 1:
                return None
            target = self.resolve(at[0], at[1][0])
        else:
            target = self.resolve(module, dotted)
        if target is None:
            return None
        for statement in self.modules[target[0]].definitions[target[1]].nodes:
            value = getattr(statement, "value", None)
            if value is not None:
                return self.constant(target[0], value)
        return None


@dataclass
class Layout:
    workflows: list[str]
    steps: list[str]
    patches: list[str]
    libraries: dict[str, str]
    units: dict[str, str]

    def record(self) -> dict[str, object]:
        return {
            "libraries": self.libraries,
            "workflows": self.workflows,
            "steps": self.steps,
            "patches": self.patches,
            "units": self.units,
        }

    @property
    def fingerprint(self) -> str:
        return _fingerprint(self.record())


def _fingerprint(record: Mapping[str, object]) -> str:
    return _hash(json.dumps(record, sort_keys=True, separators=(",", ":")), 12)


def compute(sources: Mapping[str, str] | None = None, libraries: Mapping[str, str] | None = None) -> Layout:
    """The layout of `sources` (module name -> source), by default of the installed packages."""
    program = _Program({
        name: source
        for name, source in (installed_sources() if sources is None else sources).items()
        if name != ENVIRONMENT_PACKAGE and not name.startswith(f"{ENVIRONMENT_PACKAGE}.")
    })
    workflows: list[str] = []
    steps: list[str] = []
    patches: list[str] = []
    pending: list[tuple[str, str]] = []
    for name, module in program.modules.items():
        for definition_name, definition in module.definitions.items():
            for node in definition.nodes:
                if _dbos_decorator(node, "step") is not None:
                    steps.append(_registered_name(program, name, node, "step"))
                if name.split(".")[0] == ROOT_PACKAGE and _dbos_decorator(node, "workflow") is not None:
                    workflows.append(_registered_name(program, name, node, "workflow"))
                    pending.append((name, definition_name))
        patches.extend(_patches(program, name))

    units: dict[str, str] = {}
    reached: set[tuple[str, str]] = set()
    decorated = _registrations(program)
    statements_done: set[tuple[str, int]] = set()
    module_statements: dict[str, list[str]] = {}
    while pending:
        while pending:
            key = pending.pop()
            if key in reached:
                continue
            reached.add(key)
            module, definition_name = key
            parts: list[str] = []
            for node in program.modules[module].definitions[definition_name].nodes:
                if _dbos_decorator(node, "step") is not None:
                    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    returns = [node.returns] if node.returns is not None else []
                    parts.append(
                        f"step {_registered_name(program, module, node, 'step')} {type(node).__name__}"
                        f" -> {_normalized(returns)}"
                    )
                    pending.extend(program.references(module, returns))
                else:
                    parts.append(_normalized(node))
                    pending.extend(program.references(module, [node]))
            units[f"{module}:{definition_name}"] = _hash("\n".join(parts))
        # What only a reached name's decorator or a module-level statement connects: `@registry.tool`
        # functions and `registry.add(...)` calls.
        for key, referred in decorated:
            if key not in reached and referred & reached:
                pending.append(key)
        for name, module in program.modules.items():
            for index, statement in enumerate(module.statements):
                if (name, index) in statements_done:
                    continue
                referred = program.references(name, [statement])
                if referred & reached:
                    statements_done.add((name, index))
                    module_statements.setdefault(name, []).append(_normalized(statement))
                    pending.extend(referred)
    for name, parts in module_statements.items():
        units[f"{name}:<module>"] = _hash("\n".join(sorted(parts)))
    return Layout(
        workflows=sorted(workflows),
        steps=sorted(steps),
        patches=sorted(set(patches)),
        libraries=dict(sorted((installed_libraries() if libraries is None else libraries).items())),
        units=dict(sorted(units.items())),
    )


def _registrations(program: _Program) -> list[tuple[tuple[str, str], set[tuple[str, str]]]]:
    found = []
    for name, module in program.modules.items():
        for definition_name, definition in module.definitions.items():
            decorators = [
                d
                for node in definition.nodes
                for d in getattr(node, "decorator_list", [])
                # A registration is a method of something: `@toolset.tool`, not `@dataclass(...)`.
                if isinstance(d.func if isinstance(d, ast.Call) else d, ast.Attribute)
            ]
            if decorators:
                found.append(((name, definition_name), program.references(name, decorators)))
    return found


def _registered_name(program: _Program, module: str, node: ast.stmt, kind: str) -> str:
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    decorator = _dbos_decorator(node, kind)
    if isinstance(decorator, ast.Call):
        for keyword in decorator.keywords:
            if keyword.arg == "name":
                value = program.constant(module, keyword.value)
                if value is None:
                    raise LayoutError(f"{module}.{node.name}: the name of @DBOS.{kind} must be a constant")
                return value
    return node.name


def _patches(program: _Program, module: str) -> list[str]:
    names: list[str] = []
    definitions = program.modules[module]
    nodes = [n for d in definitions.definitions.values() for n in d.nodes] + definitions.statements
    for root in nodes:
        for node in ast.walk(root):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in PATCH_CALLS
                and _dotted(node.func.value) == "DBOS"
            ):
                value = program.constant(module, node.args[0]) if node.args else None
                if value is None:
                    raise LayoutError(f"{module}: the name of DBOS.{node.func.attr} must be a constant")
                if not _PATCH_NAME.match(value):
                    raise LayoutError(f"{module}: a patch name may contain only letters, digits and . _ -")
                names.append(value)
    return names


# ---- the compatibility key ---------------------------------------------------------------------------------------------


def contract_migrations(versions: Path | None = None) -> list[str]:
    """The migrations that declare `CONTRACT`: a release before them cannot run beside one after them
    (packages/db/README.md, "Compatible migrations")."""
    if versions is None:
        spec = importlib.util.find_spec("eap_db")
        if spec is None or not spec.submodule_search_locations:
            raise LayoutError("the package eap_db is not installed")
        versions = Path(next(iter(spec.submodule_search_locations))) / "migrations" / "versions"
    found = []
    for path in sorted(versions.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if any("CONTRACT" in _bound_names(statement) for statement in tree.body):
            found.append(path.stem)
    return found


def declarations(changes: Path = CHANGES_DIR) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for path in sorted(changes.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            raise LayoutError(f"{path.name} is not JSON") from None
        _validate_declaration(path.stem, data)
        found[path.stem] = data
    return found


def _validate_declaration(name: str, data: object) -> None:
    if (
        not isinstance(data, dict)
        or data.get("kind") not in DECLARATION_KINDS
        or not isinstance(data.get("reason"), str)
        or not data["reason"].strip()
    ):
        raise LayoutError(
            f'the declaration {name} must be {{"kind": "breaking" or "compatible", "reason": "..."}} with a reason'
        )


def compatibility_key(changes: Mapping[str, Mapping[str, str]], migrations: Iterable[str]) -> str:
    """Equal for two builds when no breaking change and no contract migration lies between them."""
    breaking = sorted(name for name, data in changes.items() if data["kind"] == "breaking")
    return _hash(json.dumps([breaking, sorted(migrations)]), 12)


# ---- the record and its check ------------------------------------------------------------------------------------------


def _read_record(path: Path) -> dict[str, object]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise LayoutError(f"{path} is missing or not JSON: run --write") from None
    if not isinstance(record, dict):
        raise LayoutError(f"{path} is not a layout record: run --write")
    return record


def _differences(old: Mapping[str, object], new: Mapping[str, object]) -> list[str]:
    lines: list[str] = []
    for key in ("libraries", "units"):
        before, after = dict(old.get(key) or {}), dict(new.get(key) or {})  # type: ignore[call-overload]
        for name in sorted(before.keys() | after.keys()):
            if before.get(name) != after.get(name):
                verb = "added" if name not in before else "removed" if name not in after else "changed"
                lines.append(f"{verb}: {name}")
    for key in ("workflows", "steps", "patches"):
        before_set, after_set = set(old.get(key) or []), set(new.get(key) or [])  # type: ignore[arg-type]
        lines.extend(f"{key} added: {name}" for name in sorted(after_set - before_set))
        lines.extend(f"{key} removed: {name}" for name in sorted(before_set - after_set))
    return lines


def check(
    layout: Layout,
    record: Mapping[str, object],
    changes: Mapping[str, Mapping[str, str]],
    base: tuple[Mapping[str, object], Iterable[str]] | None = None,
) -> list[str]:
    """Problems, empty when the build matches its record and every change since `base` (its record and
    the names of its declarations) is declared."""
    current = layout.record()
    if _fingerprint(current) != _fingerprint(record):
        return [
            "the committed record does not match the sources:",
            *(f"  {line}" for line in _differences(record, current)),
            _USAGE,
        ]
    if base is None:
        return []
    base_record, base_changes = base
    if _fingerprint(base_record) == _fingerprint(record):
        return []
    new_patches = set(layout.patches) - set(base_record.get("patches") or [])  # type: ignore[arg-type]
    if new_patches or set(changes) - set(base_changes):
        return []
    return [
        "the workflow layout differs from the base branch, and no new DBOS.patch marker or declaration says why:",
        *(f"  {line}" for line in _differences(base_record, record)),
        _USAGE,
    ]


def _git(*args: str, cwd: Path) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise LayoutError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout


def base_state(ref: str, record: Path = RECORD_PATH, changes: Path = CHANGES_DIR) -> tuple[dict, list[str]] | None:
    """The record and declaration names at the merge base of `ref` and HEAD; None before the record existed."""
    root = Path(_git("rev-parse", "--show-toplevel", cwd=record.parent).strip())
    commit = _git("merge-base", ref, "HEAD", cwd=root).strip()
    record_at = record.relative_to(root).as_posix()
    if not _git("ls-tree", "--name-only", commit, "--", record_at, cwd=root).strip():
        return None
    names = _git("ls-tree", "--name-only", commit, "--", f"{changes.relative_to(root).as_posix()}/", cwd=root)
    return json.loads(_git("show", f"{commit}:{record_at}", cwd=root)), [
        Path(line).stem for line in names.splitlines() if line.endswith(".json")
    ]


def _write(layout: Layout, record: Path) -> None:
    record.write_text(json.dumps(layout.record(), indent=1) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eap_worker.layout",
        description="Print, check or record the workflow layout of this build.",
    )
    parser.add_argument("--check", action="store_true", help="fail unless the committed record matches the sources")
    parser.add_argument("--base", metavar="REF", help="with --check: every change since this ref must be declared")
    parser.add_argument("--write", action="store_true", help="record the layout of the sources")
    parser.add_argument(
        "--tree",
        metavar="ROOT",
        type=Path,
        help="with --write: rewrite the record of the checkout ROOT, which need not be installed (library versions stay)",
    )
    parser.add_argument("--compatible", metavar="NAME", help="with --write: declare a change that cannot affect replay")
    parser.add_argument("--breaking", metavar="NAME", help="with --write: declare a change older runs cannot follow")
    parser.add_argument("--reason", help="why, for --compatible or --breaking")
    args = parser.parse_args(argv)
    if args.compatible and args.breaking:
        parser.error("choose --compatible or --breaking")
    name = args.compatible or args.breaking
    if name and not (args.write and args.reason and args.reason.strip() and _SLUG.match(name)):
        parser.error("--compatible/--breaking need --write, --reason and a name of lowercase letters, digits, - and _")
    if args.tree and not (args.write and not name):
        parser.error("--tree goes with --write alone")
    try:
        if args.tree:
            # The export rewrites source files, so the public tree records its own layout (no declaration: the
            # declarations travel with the tree, and so does the compatibility key).
            record_path = args.tree / "apps/worker/src/eap_worker" / RECORD_PATH.name
            libraries = _read_record(record_path).get("libraries")
            layout = compute(tree_sources(args.tree), libraries)  # type: ignore[arg-type]
            _write(layout, record_path)
            print(f"wrote {record_path} (fingerprint {layout.fingerprint})")
            return 0
        layout = compute()
        if args.write:
            _write(layout, RECORD_PATH)
            if name:
                target = CHANGES_DIR / f"{name}.json"
                if target.exists():
                    raise LayoutError(f"{target.name} already exists: choose a new name")
                CHANGES_DIR.mkdir(exist_ok=True)
                kind = "compatible" if args.compatible else "breaking"
                target.write_text(
                    json.dumps({"kind": kind, "reason": args.reason.strip()}, indent=1) + "\n", encoding="utf-8"
                )
            print(f"wrote {RECORD_PATH.name} (fingerprint {layout.fingerprint})")
            return 0
        record = _read_record(RECORD_PATH)
        changes = declarations()
        if args.check:
            base = base_state(args.base) if args.base else None
            problems = check(layout, record, changes, base)
        else:
            # A build whose sources differ from its record was never checked: it has no identity.
            problems = check(layout, record, changes)
        if problems:
            print("\n".join(problems), file=sys.stderr)
            return 1
        # deploy/scripts/up.sh reads this line. `overlap=1`: this build's workers can run beside a later release's
        # (an application version of their own, no schedules once they are not current, a newer schema accepted).
        contracts = contract_migrations()
        print(
            f"compat={compatibility_key(changes, contracts)} fingerprint={layout.fingerprint}"
            f" patches={','.join(layout.patches)} contracts={','.join(contracts)} overlap=1"
        )
        return 0
    except LayoutError as exc:
        print(f"workflow layout: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
