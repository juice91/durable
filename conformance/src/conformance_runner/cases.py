"""Case files: the closed vocabulary, loading and validation, and `{name}` interpolation.

A case is one YAML file. A mistake in it (a misspelled step or field, an event type that is not listed,
a requirement without its `asserts` sentence) fails at collection with the file, the step index and the
field, never half way through a run.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


class CaseError(Exception):
    """A case file is wrong (or an interpolation names something that is not there)."""

    def __init__(self, path: Path | str, where: str, message: str) -> None:
        self.path = Path(path)
        self.where = where
        self.message = message
        super().__init__(f"{self.path.name}: {where}: {message}" if where else f"{self.path.name}: {message}")


@dataclass(frozen=True)
class EventTypes:
    types: set[str]
    post_end: set[str]


def load_event_types(path: Path) -> EventTypes:
    data = yaml.safe_load(Path(path).read_text()) or {}
    types = set(data.get("types") or [])
    post_end = set(data.get("post_end") or [])
    if not types:
        raise CaseError(path, "types", "the list of event types is empty")
    if not post_end <= types:
        raise CaseError(path, "post_end", f"not in types: {sorted(post_end - types)}")
    return EventTypes(types=types, post_end=post_end)


@dataclass(frozen=True)
class Step:
    name: str
    args: dict[str, Any]


@dataclass
class Case:
    id: str
    title: str
    requirements: list[str]
    asserts: dict[str, str]
    setup: list[Step]
    steps: list[Step]
    expect: dict[str, Any]
    invariants: list[str]
    known_failure: str | None
    crash: bool
    path: Path = field(default_factory=Path)


# ----------------------------------------------------------------------------- the closed vocabulary

# step name -> (allowed fields, required fields)
SETUP_STEPS: dict[str, tuple[set[str], set[str]]] = {
    "agent": ({"name", "spec", "publish"}, {"name", "spec"}),
    "workflow": ({"name", "spec", "publish"}, {"name", "spec"}),
    "mcp_server": ({"name"}, {"name"}),
}
RUN_STEPS: dict[str, tuple[set[str], set[str]]] = {
    "request": (
        {"method", "path", "json", "headers", "expect_status", "expect_json", "expect_headers", "as"},
        {"method", "path"},
    ),
    "start_run": ({"agent", "workflow", "input", "version", "as", "expect_status"}, {"as"}),
    "turn": ({"agent", "conversation", "input", "as"}, {"agent", "conversation", "as"}),
    "approve": ({"run", "step"}, {"run", "step"}),
    "reject": ({"run", "step"}, {"run", "step"}),
    "resume": ({"run", "step", "input"}, {"run", "step"}),
    "arm_crash": ({"point", "event_key"}, {"point"}),
    "await_crash": ({"within"}, set()),
    "restart_worker": (set(), set()),
    "wait": ({"run", "status", "event", "within"}, {"run"}),
    "cancel": ({"run"}, {"run"}),
}
EXPECT_BLOCKS: dict[str, tuple[set[str], set[str]]] = {
    "run": ({"run", "status", "fields"}, {"run"}),
    "events": ({"run", "story"}, {"run", "story"}),
    "sse": ({"run", "after_seq", "story"}, {"run"}),
}
INVARIANTS = {"event_integrity", "ends_once", "sse_replay", "tenant_isolation"}
CRASH_STEPS = {"arm_crash", "await_crash", "restart_worker"}
TOP_LEVEL = {"id", "title", "requirements", "asserts", "setup", "steps", "expect", "invariants", "known_failure"}


def _check_mapping(path: Path, where: str, value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise CaseError(path, where, f"expected a mapping, got {type(value).__name__}")
    return value


def _check_fields(path: Path, where: str, args: dict[str, Any], allowed: set[str], required: set[str]) -> None:
    for key in args:
        if key not in allowed:
            raise CaseError(path, f"{where}.{key}", f"unknown field (allowed: {', '.join(sorted(allowed)) or 'none'})")
    for key in sorted(required - set(args)):
        raise CaseError(path, f"{where}.{key}", "required field is missing")


def _check_story_item(path: Path, where: str, item: Any, event_types: EventTypes) -> None:
    if not isinstance(item, str) or not item:
        raise CaseError(path, where, f"a story item is a string, got {item!r}")
    if item == "...":
        return
    kind, _, step_id = item.partition(":")
    if kind not in event_types.types:
        raise CaseError(path, where, f"{kind!r} is not a listed event type (see conformance/event-types.yaml)")
    if ":" in item and not step_id:
        raise CaseError(path, where, f"{item!r} has an empty step id")


def _load_steps(path: Path, key: str, raw: Any, vocabulary: dict[str, tuple[set[str], set[str]]],
                event_types: EventTypes) -> list[Step]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise CaseError(path, key, "expected a list of steps")
    steps: list[Step] = []
    for index, entry in enumerate(raw):
        where = f"{key}[{index}]"
        if not isinstance(entry, dict) or len(entry) != 1:
            raise CaseError(path, where, "a step is a mapping with exactly one key (the step name)")
        ((name, args),) = entry.items()
        if name not in vocabulary:
            raise CaseError(path, where, f"unknown step {name!r} (known: {', '.join(sorted(vocabulary))})")
        args = _check_mapping(path, f"{where}.{name}", args)
        allowed, required = vocabulary[name]
        _check_fields(path, f"{where}.{name}", args, allowed, required)
        if name in ("start_run",) and not ({"agent", "workflow"} & set(args)):
            raise CaseError(path, f"{where}.{name}", "needs `agent` or `workflow`")
        if name == "wait":
            if not ({"status", "event"} & set(args)):
                raise CaseError(path, f"{where}.{name}", "needs `status` or `event`")
            if "event" in args:
                _check_story_item(path, f"{where}.{name}.event", args["event"], event_types)
        steps.append(Step(name=name, args=args))
    return steps


def load_case(path: Path, event_types: EventTypes) -> Case:
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise CaseError(path, "", f"not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise CaseError(path, "", "a case is a YAML mapping")
    for key in data:
        if key not in TOP_LEVEL:
            raise CaseError(path, key, f"unknown field (allowed: {', '.join(sorted(TOP_LEVEL))})")
    case_id = data.get("id")
    if not isinstance(case_id, str) or not case_id:
        raise CaseError(path, "id", "required: a non-empty string")
    requirements = data.get("requirements") or []
    asserts = data.get("asserts") or {}
    if not isinstance(requirements, list) or not all(isinstance(r, str) for r in requirements):
        raise CaseError(path, "requirements", "expected a list of requirement ids")
    if not isinstance(asserts, dict):
        raise CaseError(path, "asserts", "expected a mapping: requirement id -> the specification sentence it checks")
    for req in requirements:
        if not isinstance(asserts.get(req), str) or not asserts[req].strip():
            raise CaseError(path, f"asserts.{req}", f"requirement {req} has no `asserts` sentence")
    for req in asserts:
        if req not in requirements:
            raise CaseError(path, f"asserts.{req}", f"{req} is not listed in `requirements`")

    setup = _load_steps(path, "setup", data.get("setup"), SETUP_STEPS, event_types)
    steps = _load_steps(path, "steps", data.get("steps"), RUN_STEPS, event_types)

    expect = _check_mapping(path, "expect", data.get("expect"))
    for block, value in expect.items():
        where = f"expect.{block}"
        if block == "fake_calls":
            counts = _check_mapping(path, where, value)
            for tool, count in counts.items():
                if not isinstance(count, int):
                    raise CaseError(path, f"{where}.{tool}", "expected a call count (an integer)")
            continue
        if block not in EXPECT_BLOCKS:
            known = ", ".join(sorted([*EXPECT_BLOCKS, "fake_calls"]))
            raise CaseError(path, where, f"unknown expect block (known: {known})")
        allowed, required = EXPECT_BLOCKS[block]
        entries = value if isinstance(value, list) else [value]
        for i, entry in enumerate(entries):
            entry_where = f"{where}[{i}]" if isinstance(value, list) else where
            entry = _check_mapping(path, entry_where, entry)
            _check_fields(path, entry_where, entry, allowed, required)
            for j, item in enumerate(entry.get("story") or []):
                _check_story_item(path, f"{entry_where}.story[{j}]", item, event_types)

    invariants = data.get("invariants") or []
    if not isinstance(invariants, list):
        raise CaseError(path, "invariants", "expected a list")
    for name in invariants:
        if name not in INVARIANTS:
            raise CaseError(path, "invariants", f"unknown invariant {name!r} (known: {', '.join(sorted(INVARIANTS))})")

    known_failure = data.get("known_failure")
    if known_failure is not None and not isinstance(known_failure, str):
        raise CaseError(path, "known_failure", "expected a string naming the issue")

    return Case(
        id=case_id,
        title=str(data.get("title") or case_id),
        requirements=list(requirements),
        asserts={k: v for k, v in asserts.items()},
        setup=setup,
        steps=steps,
        expect=expect,
        invariants=list(invariants),
        known_failure=known_failure,
        crash=any(step.name in CRASH_STEPS for step in steps),
        path=path,
    )


# ----------------------------------------------------------------------------- interpolation

# `{name}` or `{name.field.sub}`; JSON text such as {"a": 1} has no identifier right after the brace.
_REFERENCE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)((?:\.[A-Za-z0-9_\-]+)*)\}")


def interpolate(value: Any, scope: Mapping[str, Any], *, path: Path | str = "<case>", where: str = "") -> Any:
    """Replace `{name}` and `{name.field}` in every string of `value` with what `scope` holds."""
    if isinstance(value, str):
        def replace(match: re.Match[str]) -> str:
            name, rest = match.group(1), match.group(2)
            if name not in scope:
                raise CaseError(path, where, f"`{{{name}}}` is not defined here (defined: {', '.join(sorted(scope)) or 'nothing'})")
            current: Any = scope[name]
            for part in [p for p in rest.split(".") if p]:
                if isinstance(current, Mapping) and part in current:
                    current = current[part]
                else:
                    raise CaseError(path, where, f"`{match.group(0)}`: {name} has no field {part!r}")
            return str(current)

        return _REFERENCE.sub(replace, value)
    if isinstance(value, list):
        return [interpolate(v, scope, path=path, where=where) for v in value]
    if isinstance(value, dict):
        return {k: interpolate(v, scope, path=path, where=where) for k, v in value.items()}
    return value
