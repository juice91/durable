"""Sub-workflows (`workflow` steps): what a spec reaches through them, and the checks shared by publish, run start and
the worker.

The API's publish, the Architect's publish tool and the worker all read the same rules here (docs/workflows/
sub-workflows.md): a step may only run a published, unarchived workflow of the same tenant; no workflow reaches itself;
nesting is bounded; an unpinned step runs the version that was the latest when the top run started.

Functions take a SQLAlchemy `Connection`."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.engine import Connection

from eap_schemas import settings as platform_settings
from eap_schemas.workflows import SubWorkflowStep, WorkflowSpec, input_markers, sub_workflow_refs

# How many levels of sub-workflows may sit below a top run: (variable, default), within DEPTH_BOUNDS, declared in
# eap_schemas.settings.
MAX_DEPTH_ENV = ("EAP_WORKFLOW_MAX_DEPTH", platform_settings.default("EAP_WORKFLOW_MAX_DEPTH"))
DEPTH_BOUNDS = (
    int(platform_settings.declared(MAX_DEPTH_ENV[0]).minimum),
    int(platform_settings.declared(MAX_DEPTH_ENV[0]).maximum),
)

_WORKFLOW = "SELECT name, archived FROM workflows WHERE id = :w AND tenant_id = :t"
_VERSION = "SELECT id, version, spec FROM workflow_versions WHERE workflow_id = :w AND tenant_id = :t AND version = :v"
_LATEST = (
    "SELECT id, version, spec FROM workflow_versions WHERE workflow_id = :w AND tenant_id = :t"
    " ORDER BY version DESC LIMIT 1"
)


def max_depth() -> int:
    """EAP_WORKFLOW_MAX_DEPTH (default 5). SettingError, naming the variable, for anything but 1..10."""
    return platform_settings.get(MAX_DEPTH_ENV[0])


def workflow_row(conn: Connection, tenant_id: str, workflow_id: str, *, lock: bool = False) -> Any:
    """(name, archived) of the tenant's workflow, None when it has no such workflow (another tenant's reads the
    same). `lock`: FOR SHARE, so an archive or a publish of it waits for this transaction."""
    sql = _WORKFLOW + (" FOR SHARE" if lock else "")
    return conn.execute(text(sql), {"w": str(workflow_id), "t": tenant_id}).first()


def workflow_version(conn: Connection, tenant_id: str, workflow_id: str, version: int | None) -> Any:
    """(id, version, spec) of the published `version`, or of the latest one for None; None when there is none."""
    params: dict[str, Any] = {"w": str(workflow_id), "t": tenant_id}
    if version is None:
        return conn.execute(text(_LATEST), params).first()
    return conn.execute(text(_VERSION), {**params, "v": version}).first()


def _parse(spec: Any) -> WorkflowSpec | None:
    try:
        return WorkflowSpec.model_validate(dict(spec))
    except (ValidationError, TypeError, ValueError):
        return None


_CALLABLE = (
    "SELECT w.id, w.slug, w.name, v.version, v.spec -> 'input_schema' AS input_schema FROM workflows w"
    " JOIN LATERAL (SELECT version, spec FROM workflow_versions WHERE workflow_id = w.id AND tenant_id = w.tenant_id"
    " ORDER BY version DESC LIMIT 1) v ON true"
    " WHERE w.tenant_id = :t AND NOT w.archived ORDER BY w.name, w.id LIMIT :n"
)
MAX_CALLABLE_WORKFLOWS = 100


def callable_workflows(conn: Connection, tenant_id: str) -> list[dict[str, Any]]:
    """The workflows a `workflow` step may run: published and not archived, by name (at most
    MAX_CALLABLE_WORKFLOWS): `{id (slug, else uuid), row_id, name, published_version, input_schema}`."""
    rows = conn.execute(text(_CALLABLE), {"t": tenant_id, "n": MAX_CALLABLE_WORKFLOWS}).all()
    return [
        {"id": r.slug or str(r.id), "row_id": str(r.id), "name": r.name, "published_version": r.version,
         "input_schema": r.input_schema or {}}
        for r in rows
    ]


def referenced_workflow_ids(spec: Any) -> list[str]:
    """The workflow ids a stored spec's `workflow` steps name (at every depth), each once, in spec order; [] for a
    spec that does not parse. Publishing needs `run` on each of them."""
    parsed = spec if isinstance(spec, WorkflowSpec) else _parse(spec)
    if parsed is None:
        return []
    return list(dict.fromkeys(str(step.workflow_id) for step in sub_workflow_refs(parsed)))


def referenced_specs(conn: Connection, tenant_id: str, spec: dict[str, Any] | WorkflowSpec) -> list[dict[str, Any]]:
    """The stored specs of every published workflow `spec` reaches through `workflow` steps, at any depth, each
    version once (an unpinned step: the latest version now). What does not resolve is left out."""
    root = spec if isinstance(spec, WorkflowSpec) else _parse(spec)
    found: list[dict[str, Any]] = []
    if root is None:
        return found
    seen: set[tuple[str, int]] = set()
    todo = list(sub_workflow_refs(root))
    while todo:
        step = todo.pop(0)
        row = workflow_version(conn, tenant_id, str(step.workflow_id), step.version)
        if row is None or (str(step.workflow_id), row.version) in seen:
            continue
        seen.add((str(step.workflow_id), row.version))
        found.append(dict(row.spec))
        child = _parse(row.spec)
        if child is not None:
            todo += sub_workflow_refs(child)
    return found


def tool_workflow_specs(conn: Connection, tenant_id: str, agent_spec: Any) -> list[dict[str, Any]]:
    """The stored specs of the published workflows an agent spec (JSON) calls as tools (`workflow_tools`: the pinned
    version, else the latest now), with every workflow those reach through `workflow` steps. What does not resolve is
    left out."""
    refs = agent_spec.get("workflow_tools") if isinstance(agent_spec, dict) else None
    found: list[dict[str, Any]] = []
    for ref in refs if isinstance(refs, (list, tuple)) else ():
        if not isinstance(ref, dict) or not isinstance(ref.get("workflow_id"), str):
            continue
        version = ref.get("version")
        row = workflow_version(conn, tenant_id, ref["workflow_id"], version if isinstance(version, int) else None)
        if row is not None:
            found += [dict(row.spec), *referenced_specs(conn, tenant_id, dict(row.spec))]
    return found


def resolve_pins(conn: Connection, tenant_id: str, spec: WorkflowSpec) -> dict[str, int]:
    """`{workflow id: version}` for every UNPINNED step reachable from `spec` (its own and its descendants'): the
    latest published version now. The worker records it once, when the top run starts, and every run of the tree
    uses it. A workflow with no published version (or archived) is absent: its step then fails."""
    pins: dict[str, int] = {}
    seen: set[tuple[str, int]] = set()
    todo = list(sub_workflow_refs(spec))
    while todo:
        step = todo.pop(0)
        workflow_id = str(step.workflow_id)
        version = step.version if step.version is not None else pins.get(workflow_id)
        row = workflow_version(conn, tenant_id, workflow_id, version)
        if row is None:
            continue
        if step.version is None:
            pins[workflow_id] = row.version
        if (workflow_id, row.version) in seen:
            continue
        seen.add((workflow_id, row.version))
        child = _parse(row.spec)
        if child is not None:
            todo += sub_workflow_refs(child)
    return pins


def input_errors(schema: dict[str, Any], value: Any) -> list[tuple[tuple[Any, ...], str]]:
    """`(path, keyword)` of each way `value` fails a workflow's input schema, checked with an empty
    referencing.Registry (no remote $ref is ever retrieved). Never jsonschema's message: it quotes the value.
    A schema that cannot be applied is one error with the keyword `invalid_schema`."""
    import jsonschema
    from referencing import Registry

    try:
        cls = jsonschema.validators.validator_for(schema)
        cls.check_schema(schema)
        errors = sorted(cls(schema, registry=Registry()).iter_errors(value), key=lambda e: [str(p) for p in e.absolute_path])
        return [(tuple(e.absolute_path), str(e.validator)) for e in errors]
    except Exception:  # noqa: BLE001 - SchemaError, an unresolvable $ref, ...
        return [((), "invalid_schema")]


def _literal_input_problems(step: SubWorkflowStep, schema: dict[str, Any]) -> list[str]:
    """Publish-time input check: the step's input validated as written. An error at or under a `$ref` /
    `$template` marker, or about a value that holds one, is skipped (known only at run time); missing and unknown
    fields are real whatever the markers resolve to."""
    marked = [(field, *path) for field, value in step.input.items() for path, _k, _p in input_markers(value)]
    problems: list[str] = []
    for path, keyword in input_errors(schema, step.input):
        if any(path[: len(m)] == m for m in marked):
            continue
        if keyword not in ("required", "additionalProperties") and any(m[: len(path)] == path for m in marked):
            continue
        where = ".".join(str(part) for part in path)
        what = f"input '{where}'" if where else "input"
        problems.append(
            f"step '{step.id}': {what} does not match the input schema of workflow '{step.workflow_id}' "
            f"(its '{keyword}' keyword)"
        )
    return list(dict.fromkeys(problems))


@dataclass
class _Walk:
    conn: Connection
    tenant_id: str
    lock: bool

    def __post_init__(self) -> None:
        # (workflow id, version) -> levels of sub-workflows from it, itself included.
        self.heights: dict[tuple[str, int], int] = {}
        self.cycle: list[str] | None = None

    def height(self, workflow_id: str, row: Any, path: list[tuple[str, str]]) -> int:
        """Levels of the tree under `row` (1: a leaf); records the first cycle found (as workflow names)."""
        key = (workflow_id, row.version)
        if key in self.heights:
            return self.heights[key]
        best = 1
        spec = _parse(row.spec)
        for step in sub_workflow_refs(spec) if spec is not None else ():
            child_id = str(step.workflow_id)
            ids = [i for i, _ in path]
            if child_id in ids:
                at = ids.index(child_id)
                self.cycle = self.cycle or [n for _, n in path[at:]] + [path[at][1]]
                continue
            workflow = workflow_row(self.conn, self.tenant_id, child_id, lock=self.lock)
            child = None if workflow is None else workflow_version(self.conn, self.tenant_id, child_id, step.version)
            if child is None:
                continue  # checked when `row` was published; the run reports it
            best = max(best, 1 + self.height(child_id, child, [*path, (child_id, workflow.name)]))
        self.heights[key] = best
        return best


def sub_workflow_problems(
    conn: Connection, spec: WorkflowSpec, tenant_id: str, *, workflow_id: str | None = None, lock: bool = False
) -> list[str]:
    """What is wrong with the `workflow` steps of `spec`, one message per problem naming the step. `workflow_id`:
    the workflow being published (None when only the references matter, e.g. at run start), for the cycle check.
    `lock` (publish): the referenced workflow rows are locked FOR SHARE until the transaction ends, so two
    publishes that would close a cycle cannot both pass (the database refuses one)."""
    steps = sub_workflow_refs(spec)
    if not steps:
        return []
    problems: list[str] = []
    limit = max_depth()
    root_id = None if workflow_id is None else str(workflow_id)
    walk = _Walk(conn, tenant_id, lock)
    too_deep: list[str] = []
    for step in sorted(steps, key=lambda s: str(s.workflow_id)) if lock else steps:  # one lock order
        child_id = str(step.workflow_id)
        if child_id == root_id:
            problems.append(f"step '{step.id}': workflow_cycle: '{spec.name}' -> '{spec.name}': a workflow cannot run itself")
            continue
        workflow = workflow_row(conn, tenant_id, child_id, lock=lock)
        if workflow is None:
            problems.append(f"step '{step.id}': workflow '{child_id}' was not found")
            continue
        if workflow.archived:
            problems.append(f"step '{step.id}': workflow '{child_id}' ('{workflow.name}') is archived")
            continue
        row = workflow_version(conn, tenant_id, child_id, step.version)
        if row is None:
            wanted = "" if step.version is None else f" {step.version}"
            problems.append(
                f"step '{step.id}': workflow '{child_id}' ('{workflow.name}') has no published version{wanted} "
                "(a draft cannot be run as a step)"
            )
            continue
        child = _parse(row.spec)
        if child is not None:
            problems += _literal_input_problems(step, child.input_schema)
        path = [(child_id, workflow.name)]
        if root_id is not None:
            path.insert(0, (root_id, spec.name))
        walk.cycle = None
        walk.heights.clear()  # a cycle depends on the path that reached a node
        levels = walk.height(child_id, row, path)
        if walk.cycle is not None:
            problems.append(f"step '{step.id}': workflow_cycle: {' -> '.join(walk.cycle)}")
        elif levels > limit:
            too_deep.append(step.id)
    problems += [
        f"step '{step_id}': workflow_depth_exceeded: sub-workflows nest at most {limit} levels deep "
        f"({MAX_DEPTH_ENV[0]})"
        for step_id in too_deep
    ]
    return problems


__all__ = [
    "DEPTH_BOUNDS",
    "MAX_CALLABLE_WORKFLOWS",
    "MAX_DEPTH_ENV",
    "callable_workflows",
    "input_errors",
    "max_depth",
    "referenced_specs",
    "referenced_workflow_ids",
    "resolve_pins",
    "sub_workflow_problems",
    "tool_workflow_specs",
    "workflow_row",
    "workflow_version",
]
