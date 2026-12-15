"""The shared half of both converters: a source graph of translated nodes becomes Architect-format steps.

A converter translates each source node into a `Unit` (a step, a pass-through, a branch or a loop). `emit` lays the
units out as steps with explicit `next`, `check_references` replaces every reference a step could not read, and
`bundle` validates the result against the compiler and writes the report.

How a graph becomes steps: without a branch the nodes run one after another in topological order. With branches each
step names its `next`; parts of a fan-out that share no node run one after another, and a join the format cannot express
keeps its first path and records an open item.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from eap_schemas.architect import (
    Allowlist,
    AllowlistAgent,
    AllowlistModel,
    ArchitectAgentSpec,
    ArchitectWorkflowSpec,
    compile_agent,
    compile_workflow,
)
from eap_schemas.output import OutputSpec
from eap_schemas.workflow_input_defaults import INPUT_DEFAULT_KEY
from eap_schemas.workflows import MAX_STEPS
from eap_workflow_import.clean import Cleaner
from eap_workflow_import.findings import Addresses, DetectedEmail, Findings, name_secrets, storable
from eap_workflow_import.model import (
    HARMLESS_WARNINGS,
    BoundSecret,
    EmailInput,
    ConversionReport,
    ImportBundle,
    ImportSource,
    ImportWarning,
    OpenItem,
    RequiredConnection,
    RequiredSecret,
    StepSource,
)
from eap_workflow_import.parameters import MAX_TOTAL_BYTES, safe_parameters

END = "end"
MAX_CASES = 8
MAX_PER_ITEM = 100
MAX_NESTING = 4  # loops inside loops
MAX_AGENTS = 20
MAX_NOTES = 200
UNBOUND = "mcp_server_unbound"  # an `mcp_tool` step whose server a person has to choose
LOST_WRITE = "lost_write_stops_run"  # `on_error: continue` does not keep a write with no complete answer
COSMETIC = frozenset({"noOp", "stickyNote"})
_ANY_MODEL = AllowlistModel(id="import:none", provider="import")
PLACEHOLDER = re.compile(r"\{\{ ((?:input|steps|loop)[A-Za-z0-9_.-]*) \}\}")


@dataclass
class Unit:
    """One source node as the layout sees it. `outputs` are its successors per output."""

    node_id: str
    source_type: str
    kind: str = "pass"  # pass | step | branch | loop
    step: dict[str, Any] | None = None
    outputs: list[list[str]] = field(default_factory=list)
    cases: list[tuple[dict[str, Any], int]] = field(default_factory=list)  # (condition, output index)
    default: int | None = None
    body: list[str] = field(default_factory=list)  # a loop's first body nodes

    def successors(self) -> list[str]:
        return list(dict.fromkeys(target for output in self.outputs for target in output))


def reference(path: str) -> dict[str, str]:
    return {"$ref": path}


def body_secret(context: "Context", step_id: str, host: str):
    """What a credential field of a JSON request body becomes (`json_template`'s `secret`)."""
    def replaced(name: str, value: str | None) -> str:
        context.warn("literal_secret", step_id)
        return context.secret(step_id, f"body {host}", value, f"body {name}")

    return replaced


class Context:
    """What one conversion collects."""

    def __init__(
        self, source: ImportSource, allowlist: Allowlist, secret_names: Mapping[str, str] | None = None,
        email_defaults: Iterable[str] = (),
    ) -> None:
        self.source = source
        self.allowlist = allowlist
        self.offered = {tool.id for tool in allowlist.tools}
        self.addresses = Addresses(source.sha256[:12])
        self.clean = Cleaner(self.note, self.addresses.marker)
        self.secret_names = dict(secret_names or {})  # placeholder reference -> the name a person chose
        self.email_defaults = frozenset(email_defaults)
        self._values: list[tuple[str, str, str, str, str, str]] = []
        self.email_inputs: list[EmailInput] = []
        self.emails: list[DetectedEmail] = []
        self.workflows = 0
        self.here: tuple[str | None, str | None] = (None, None)  # (step id, node type) being translated
        self.node_parameters: dict[str, Any] = {}  # step id -> the raw parameters of the node it came from
        self._ids: dict[str, int] = {}
        self._secrets: list[dict[str, Any]] = []
        self._connections: dict[tuple[str, str], list[str]] = {}
        self._warnings: dict[ImportWarning, None] = {}
        self.open_items: list[OpenItem] = []
        self.sources: list[StepSource] = []
        self.agents: list[ArchitectAgentSpec] = []
        self.suggested: dict[str, None] = {}

    # ---------------------------------------------------------------- records
    def new_id(self, stem: str, suffix: str = "") -> str:
        self._ids[stem] = number = self._ids.get(stem, 0) + 1
        return f"{stem}_{number}{suffix}"

    def warn(self, code: str, step_id: str | None = None, node_type: str | None = None, detail: str | None = None) -> None:
        if len(self._warnings) < MAX_NOTES:
            self._warnings[ImportWarning(code=code, step_id=step_id, source_node_type=node_type, detail=detail)] = None

    def note(self, code: str) -> None:
        self.warn(code, *self.here)

    def todo(self, node_type: str, code: str, step_id: str | None = None) -> dict[str, Any]:
        step_id = step_id or self.new_id("todo")
        self.open_items.append(OpenItem(code=code, step_id=step_id, source_node_type=node_type))
        return {"kind": "todo", "id": step_id, "source_node_type": node_type, "reason": code}

    def secret(self, step_id: str, hint: str, value: str | None = None, field: str = "") -> str:
        """A reference to a secret: the name a person chose for this place, or else one derived from the file (so it
        is no existing one) that a person must store. `value` is the file's literal, kept for them to confirm."""
        name = f"secret:import-{self.source.sha256[:8]}-{len(self._secrets) + 1}"
        chosen = self.secret_names.get(name)
        self._secrets.append({"reference": name, "used_by": (step_id,), "hint": hint, "chosen": chosen})
        if storable(value):
            self._values.append((name, value, self.addresses.node, field, hint, step_id))
        return name if chosen is None else f"secret:{chosen}"

    def at_node(self, name: str, node_type: str) -> None:
        """The node being translated: its secrets and addresses are listed under it."""
        self.addresses.node, self.addresses.node_type = name, node_type

    def located(self, step_id: str | None, since: int) -> None:
        """The addresses first seen since `since` belong to the step of the node just translated."""
        for found in self.addresses.since(since):
            found.step_id = step_id

    def connect(self, kind: str, service: str, used_by: str | None) -> None:
        users = self._connections.setdefault((kind, service), [])
        if used_by is not None and used_by not in users:
            users.append(used_by)

    def suggest(self, line: str) -> None:
        self.suggested[line] = None

    def tool(self, step_id: str, tool: str, params: dict[str, Any], node_type: str, **extra: Any) -> dict[str, Any]:
        if tool not in self.offered:
            self.warn("tool_not_offered", step_id, node_type, tool)
            return self.todo(node_type, "unmapped_node", step_id)
        if tool == "http.request" and params["method"] != "GET":
            self._lost_write(step_id, node_type, extra)
        return {"kind": "tool", "id": step_id, "tool": tool, "params": params, **extra}

    def mcp_tool(
        self, step_id: str, tool: str, params: dict[str, Any], node_type: str, service: str, **extra: Any
    ) -> dict[str, Any]:
        """An `mcp_tool` step for a node that names its tool. No server of the file travels: a person chooses one,
        and until then the open item stands and publishing is refused."""
        self.open_items.append(OpenItem(code=UNBOUND, step_id=step_id, source_node_type=node_type))
        self.connect("mcp_server", service, step_id)
        self._lost_write(step_id, node_type, extra)  # nothing says the tool only reads, so it counts as a write
        return {"kind": "mcp_tool", "id": step_id, "tool": tool, "params": params, **extra}

    def _lost_write(self, step_id: str, node_type: str, extra: dict[str, Any]) -> None:
        """A write that was sent and got no complete answer ends the run `needs_attention`; `continue` keeps only
        an error (eap_worker.http_tool, eap_worker.workflow_mcp), so the file's workflow would have gone on."""
        if extra.get("on_error") == "continue":
            self.warn(LOST_WRITE, step_id, node_type)

    def tool_name(self, value: Any) -> str | None:
        """A tool name the file writes out, as a step may hold it; None for an expression or anything unusual."""
        if not isinstance(value, str) or len(value) > 128:
            return None
        return value if self.clean.identifier(value, "") == value and value else None

    def agent(self, instructions: str, *, tools: Iterable[str] = (), schema: dict[str, Any] | None = None,
              memory: bool = False, node_type: str, step_id: str) -> str:
        """The agent for one configuration (the same configuration is one agent), by its id in the bundle."""
        if schema is not None:
            try:
                OutputSpec(json_schema=schema)
            except ValidationError:
                self.warn("output_schema_dropped", step_id, node_type)
                schema = None
        wanted = tuple(dict.fromkeys(tools))
        granted = tuple(tool for tool in wanted if tool in self.offered)
        for tool in set(wanted) - set(granted):
            self.warn("tool_not_offered", step_id, node_type, tool)
        text = instructions.strip() or "Do the task described in the input."
        for agent in self.agents:
            if (agent.instructions, agent.tools, agent.output_schema, agent.memory) == (text, granted, schema, memory):
                return str(agent.id)
        number = len(self.agents) + 1
        agent = ArchitectAgentSpec(
            name=f"Imported agent {number}", id=f"imported-agent-{number}",
            description=f"Imported from {self.source.format}.", instructions=text, tools=granted, memory=memory,
            output_schema=schema,
        )
        self.agents.append(agent)
        return str(agent.id)

    def parameters_of(self, step_id: str | None, raw: Any) -> None:
        """The raw parameters of the node that became `step_id`; kept (cleaned) only if the step stays open."""
        if step_id is not None:
            self.node_parameters[step_id] = raw

    # ---------------------------------------------------------------- layout
    def emit(self, units: dict[str, Unit], entries: list[str], stop: frozenset[str] = frozenset(),
             depth: int = 0) -> list[dict[str, Any]]:
        if not stop:
            self._laid: set[str] = set()  # a node is laid out once, also when two loops lead to it
        order, back = _order(units, entries, stop)
        self._laid.update(order)
        if not order:
            return []
        if back:
            self.warn("cycle_removed", node_type=units[order[0]].source_type)
        inside = set(order)
        successors = {
            n: [t for t in units[n].successors() if t in inside and (n, t) not in back] for n in order
        }
        for node in order:
            unit = units[node]
            if unit.kind == "loop":
                body = [] if depth >= MAX_NESTING else self.emit(
                    units, unit.body, stop | inside | self._laid, depth + 1)
                assert unit.step is not None
                if body:
                    unit.step["body"] = {"steps": body}
                else:
                    unit.step = self.todo(unit.source_type, "unmapped_node", unit.step["id"])
                    unit.kind = "step"
        if not any(units[n].kind == "branch" for n in order):
            steps = [dict(units[n].step) for n in order if units[n].step is not None]
            if len(entries) > 1 or any(len(successors[n]) > 1 for n in order):
                self.warn("fan_out_serialised")
            for step, following in zip(steps, [*steps[1:], None]):
                step["next"] = following["id"] if following else END
            return steps
        return self._emit_branches(units, entries, order, successors)

    def _emit_branches(
        self, units: dict[str, Unit], entries: list[str], order: list[str], successors: dict[str, list[str]]
    ) -> list[dict[str, Any]]:
        after: dict[str, str] = {}  # node -> where its path continues when it has no successor
        steps: dict[str, dict[str, Any]] = {}
        ending: list[str] = []  # the id of the shared return step, made on demand

        def below(node: str) -> set[str]:
            seen: set[str] = set()
            todo = [node]
            while todo:
                current = todo.pop()
                if current not in seen:
                    seen.add(current)
                    todo.extend(successors.get(current, ()))
            return seen

        def head(node: str, seen: frozenset[str] = frozenset()) -> str:
            unit = units[node]
            if unit.step is not None:
                return unit.step["id"]
            if node in seen:
                return after.get(node, END)
            return join(node, successors[node], seen | {node})

        def join(node: str, targets: list[str], seen: frozenset[str] = frozenset()) -> str:
            """The step that starts `targets`: one of them, or all in turn when they share no node."""
            outer = after.get(node, END)
            if not targets:
                return outer
            if len(targets) > 1:
                parts = [below(t) for t in targets]
                if any(a & b for i, a in enumerate(parts) for b in parts[i + 1:]):
                    for dropped in targets[1:]:
                        step = self.todo(units[dropped].source_type, "branch_value_merge")
                        steps[step["id"]] = {**step, "next": head(targets[0], seen)}
                        return step["id"]
                self.warn("fan_out_serialised")
            following = outer
            for target, part in reversed([(t, below(t)) for t in targets]):
                for inner in part:
                    after[inner] = following
                following = head(target, seen)
            return following

        def real(target: str) -> str:
            if target != END:
                return target
            if not ending:
                ending.append(self.new_id("ret_end"))
            return ending[0]

        for node in order:
            unit = units[node]
            if unit.kind == "branch":
                assert unit.step is not None
                cases = []
                for condition, output in unit.cases[:MAX_CASES]:
                    targets = [
                        t for t in (unit.outputs[output] if output < len(unit.outputs) else []) if t in successors[node]]
                    cases.append({"when": condition, "next": real(join(node, targets))})
                if len(unit.cases) > MAX_CASES:
                    self.warn("branch_dropped", unit.step["id"], unit.source_type)
                other = unit.default
                targets = [] if other is None or other >= len(unit.outputs) else [
                    t for t in unit.outputs[other] if t in successors[node]]
                steps[unit.step["id"]] = {**unit.step, "cases": cases, "default": real(join(node, targets))}
            elif unit.step is not None:
                steps[unit.step["id"]] = {**unit.step, "next": join(node, successors[node])}
        if ending:
            steps[ending[0]] = self.tool(ending[0], "workflow.return", {"value": None}, "end")
        starts = [head(entry) for entry in entries if entry in successors]
        first = next((s for s in starts if s in steps), next(iter(steps), None))
        if first is None:
            return []
        if len(set(starts)) > 1:
            self.warn("fan_out_serialised")
        # Only what the first step reaches stays (a path a join dropped is gone).
        reached: dict[str, None] = {}
        todo = [first]
        while todo:
            current = todo.pop(0)
            if current in reached or current not in steps:
                continue
            reached[current] = None
            todo.extend(_targets(steps[current]))
        return [steps[i] for i in reached]

    # ---------------------------------------------------------------- references
    def check_references(self, steps: list[dict[str, Any]], outer: frozenset[str] = frozenset(),
                         loops: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
        """Replace every reference a step cannot read on every path with an empty value, and put a todo before it."""
        if not steps:
            return steps
        dominators = _dominators(steps)
        out: list[dict[str, Any]] = []
        moved: dict[str, str] = {}  # step id -> the todo now before it
        for step in steps:
            readable = outer | (dominators[step["id"]] - {step["id"]})
            broken = False

            def allowed(path: str) -> bool:
                parts = path.split(".")
                if parts[0] == "input":
                    return True
                if parts[0] == "steps":
                    return len(parts) > 2 and parts[1] in readable
                return len(parts) > 2 and parts[1] in loops

            def scrub(value: Any) -> Any:
                nonlocal broken
                if isinstance(value, dict):
                    if "$ref" in value:
                        if allowed(value["$ref"]):
                            return value
                        broken = True
                        return ""
                    if "op" in value and value["op"] == "exists" and not allowed(value["left"].get("$ref", "")):
                        broken = True
                        return {"op": "eq", "left": "", "right": "unreadable"}
                    if "$template" in value:
                        return {"$template": strings(value["$template"])}
                    return {k: scrub(v) for k, v in value.items()}
                if isinstance(value, list):
                    return [scrub(v) for v in value]
                return value

            def strings(value: Any) -> Any:
                nonlocal broken
                if isinstance(value, str):
                    def keep(match: re.Match[str]) -> str:
                        nonlocal broken
                        if allowed(match.group(1)):
                            return match.group(0)
                        broken = True
                        return ""
                    return PLACEHOLDER.sub(keep, value)
                if isinstance(value, dict):
                    return {k: strings(v) for k, v in value.items()}
                if isinstance(value, list):
                    return [strings(v) for v in value]
                return value

            fixed = dict(step)
            node_type = next((s.source_node_type for s in self.sources if s.step_id == step["id"]), "unknown")
            for name in ("params", "input", "cases", "items", "state"):
                if name in fixed:
                    fixed[name] = scrub(fixed[name])
            if fixed["kind"] == "foreach" and broken:  # nothing to loop over: the whole loop is open
                out.append({**self.todo(node_type, "unreadable_reference", step["id"]), "next": step["next"]})
                continue
            if "body" in fixed:
                body = self.check_references(fixed["body"]["steps"], frozenset(readable), loops | {step["id"]})
                fixed["body"] = {"steps": body}
                inner = frozenset(s["id"] for s in body)
                for name in ("until", "while", "carry"):
                    if name in fixed:
                        before = readable
                        readable = readable | inner
                        fixed[name] = scrub(fixed[name])
                        readable = before
            if broken:
                gap = self.todo(node_type, "unreadable_reference")
                self.parameters_of(gap["id"], self.node_parameters.get(step["id"]))
                moved[step["id"]] = gap["id"]
                out.append({**gap, "next": step["id"]})
            out.append(fixed)
        for step in out:
            _retarget(step, moved)
        return out


def _targets(step: dict[str, Any]) -> list[str]:
    found = [case["next"] for case in step.get("cases") or ()] if step["kind"] == "branch" else []
    found += [step[name] for name in ("default", "next", "timeout_next") if isinstance(step.get(name), str)]
    return [t for t in found if t != END]


def _retarget(step: dict[str, Any], moved: dict[str, str]) -> None:
    """Point every edge at a step's new entry, except the todo's own edge to the step it stands before."""
    own = step["id"]
    for name in ("next", "default", "timeout_next"):
        target = step.get(name)
        if isinstance(target, str) and target in moved and moved[target] != own:
            step[name] = moved[target]
    if step["kind"] == "branch":
        step["cases"] = [{**c, "next": moved.get(c["next"], c["next"])} for c in step["cases"]]


def _order(units: dict[str, Unit], entries: list[str], stop: frozenset[str]) -> tuple[list[str], set[tuple[str, str]]]:
    """The nodes reachable from `entries` in topological order, and the edges that close a cycle (left out)."""
    state: dict[str, int] = {}
    finished: list[str] = []
    back: set[tuple[str, str]] = set()
    for root in reversed(entries):
        if root in state or root in stop or root not in units:
            continue
        stack = [(root, iter(reversed(units[root].successors())))]
        state[root] = 1
        while stack:
            node, children = stack[-1]
            for child in children:
                if child in stop or child not in units:
                    continue
                if state.get(child) == 1:
                    back.add((node, child))
                elif child not in state:
                    state[child] = 1
                    stack.append((child, iter(reversed(units[child].successors()))))
                    break
            else:
                state[node] = 2
                finished.append(node)
                stack.pop()
    return finished[::-1], back


def _dominators(steps: list[dict[str, Any]]) -> dict[str, set[str]]:
    """For each step, the steps on every path from the first one to it (itself included)."""
    ids = [s["id"] for s in steps]
    preds: dict[str, set[str]] = {i: set() for i in ids}
    for step in steps:
        for target in _targets(step):
            if target in preds:
                preds[target].add(step["id"])
    found = {i: set(ids) for i in ids}
    found[ids[0]] = {ids[0]}
    changed = True
    while changed:
        changed = False
        for i in ids[1:]:
            before = [found[p] for p in preds[i]]
            value = (set.intersection(*before) if before else set()) | {i}
            if value != found[i]:
                found[i], changed = value, True
    return found


def _count(steps: list[dict[str, Any]]) -> int:
    return sum(1 + _count((s.get("body") or {}).get("steps", [])) for s in steps)


def _fit(context: Context, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """At most MAX_STEPS steps: the rest is replaced by one open item."""
    if _count(steps) <= MAX_STEPS:
        return steps
    context.warn("too_many_steps", detail=str(_count(steps)))
    kept: list[dict[str, Any]] = []
    room = MAX_STEPS - 1
    for step in steps:
        size = _count([step])
        if size > room:
            break
        kept.append(step)
        room -= size
    last = context.todo("workflow", "unmapped_node")
    names = {s["id"] for s in kept} | {last["id"]}
    for step in kept:
        for name in ("next", "default", "timeout_next"):
            if isinstance(step.get(name), str) and step[name] != END and step[name] not in names:
                step[name] = last["id"]
        if step["kind"] == "branch":
            step["cases"] = [{**c, "next": c["next"] if c["next"] in names else last["id"]} for c in step["cases"]]
    if kept and kept[-1]["kind"] != "branch" and kept[-1].get("next") == END:
        kept[-1]["next"] = last["id"]
    return [*kept, {**last, "next": END}]


def _stand_in(context: Context, spec: ArchitectWorkflowSpec) -> None:
    """The compiler's own checks, against the tenant's allowlist plus the bundle's agents."""
    rows = tuple(
        AllowlistAgent(id=a.id, name=a.name, row_id=f"00000000-0000-4000-8000-{n:012d}")
        for n, a in enumerate(context.agents, start=1)
    )
    compile_workflow(spec, context.allowlist.model_copy(update={"agents": rows}))


def workflow(context: Context, name: str, steps: list[dict[str, Any]], inputs: dict[str, Any],
             required: Iterable[str] = ()) -> ArchitectWorkflowSpec | None:
    """The workflow of the laid-out steps, valid by construction or reduced to open items."""
    steps, addresses, read = context.addresses.apply(steps, inputs)
    if not steps:
        return None
    steps = _fit(context, context.check_references(steps))
    index = context.workflows
    context.workflows += 1
    defaulted: set[str] = set()
    for name, found in addresses:
        key = f"email-{len(context.emails) + 1}"
        inputs[name] = {"type": "string", "description": "An e-mail address the imported file used."}
        if key in context.email_defaults:
            inputs[name] |= {"default": found.address, INPUT_DEFAULT_KEY: True}
            defaulted.add(name)
        context.emails.append(DetectedEmail(key, name, index, found.node, found.field, found.address))
        context.email_inputs.append(EmailInput(
            key=key, input=name, workflow=index, step_id=found.step_id, source_node_type=found.node_type,
            has_default=name in defaulted))
    schema: dict[str, Any] = {"type": "object", "properties": inputs}
    needed = [n for n in required if n in inputs]
    needed += [name for name, _ in addresses if name in read and name not in defaulted]
    if needed:
        schema["required"] = needed
    base = {"name": name, "description": f"Imported from {context.source.format}.", "input_schema": schema}
    try:
        spec = ArchitectWorkflowSpec.model_validate({**base, "steps": steps})
        _stand_in(context, spec)
        return spec
    except (ValueError, KeyError, TypeError):
        # Something the layout produced does not compile: keep one open item per source node, in file order.
        context.warn("conversion_fallback")
        context.open_items.clear()
        types = [s.source_node_type for s in context.sources if s.step_id][: MAX_STEPS] or ["workflow"]
        fallback = [context.todo(node_type, "unmapped_node") for node_type in types]
        if "required" in schema:  # no step reads an address any more
            unread = {name for name, _ in addresses}
            schema["required"] = [n for n in schema["required"] if n not in unread]
        spec = ArchitectWorkflowSpec.model_validate({**base, "steps": fallback})
        _stand_in(context, spec)
        return spec


def findings(context: Context, made: ImportBundle) -> Findings:
    """What a person confirms about this bundle: only the secrets the report still names."""
    offered = {r.reference for r in made.report.required_secrets}
    bound = {r.reference for r in made.report.bound_secrets}
    kept = [row for row in context._values if row[0] in offered or f"secret:{context.secret_names.get(row[0])}" in bound]
    parameters: dict[str, Any] = {}
    room = MAX_TOTAL_BYTES
    for item in made.report.open_items:
        found = safe_parameters(context.node_parameters.get(item.step_id))
        size = len(json.dumps(found, ensure_ascii=False).encode())
        if found and size <= room:
            parameters[item.step_id] = found
            room -= size
    return Findings(secrets=name_secrets(kept), emails=tuple(context.emails), open_parameters=parameters)


def bundle(context: Context, workflows: list[ArchitectWorkflowSpec]) -> ImportBundle:
    used = {
        step.agent for w in workflows for step in _walk(w.steps) if getattr(step, "agent", None)
    }
    if workflows:
        context.agents = [a for a in context.agents if a.id in used]
    check = context.allowlist
    if check.default_model is None:  # the drafts' shape is checked here; the model is the save's question
        check = check.model_copy(update={"models": (_ANY_MODEL,), "default_model": _ANY_MODEL.id})
    for agent in context.agents:
        compile_agent(agent, check)
    present = {step.id for w in workflows for step in _walk(w.steps)}
    open_items = tuple(i for i in context.open_items if i.step_id in present)
    listed = [s for s in context._secrets if not workflows or set(s["used_by"]) & present]
    secrets = tuple(
        RequiredSecret(reference=s["reference"], used_by=s["used_by"], hint=s["hint"])
        for s in listed if s["chosen"] is None
    )
    bound: dict[str, tuple[str, ...]] = {}
    for s in listed:
        if s["chosen"] is not None:
            reference_ = f"secret:{s['chosen']}"
            bound[reference_] = tuple(dict.fromkeys((*bound.get(reference_, ()), *s["used_by"])))
    email_inputs = tuple(
        e if e.step_id in present else e.model_copy(update={"step_id": None}) for e in context.email_inputs
    )
    connections = tuple(
        RequiredConnection(kind=kind, service=service, used_by=tuple(users))
        for (kind, service), users in context._connections.items()
    )
    # not for a step the layout dropped or replaced with an open item
    written = {s.id for w in workflows for s in _walk(w.steps) if getattr(s, "kind", None) in ("tool", "mcp_tool")}
    warnings = tuple(w for w in context._warnings if w.code != LOST_WRITE or w.step_id in written)
    sources = tuple(
        StepSource(source_node_type=s.source_node_type, step_id=s.step_id if s.step_id in present or not workflows else None)
        for s in context.sources
    )
    gaps = {i.step_id for i in open_items if i.code != UNBOUND}  # a step that only lacks its server is mapped
    # a source node maps when it left no open item: a step, an agent, or a trigger or pass-through that needs none
    mapped = any(s.source_node_type.rsplit(".", 1)[-1] not in COSMETIC and s.step_id not in gaps for s in sources)
    if open_items and not mapped:
        outcome = "rejected"
    elif open_items or any(w.code not in HARMLESS_WARNINGS for w in warnings):
        outcome = "partial"
    elif secrets or connections or any(not e.has_default for e in email_inputs):
        outcome = "needs_setup"
    else:
        outcome = "lossless"
    report = ConversionReport(
        outcome=outcome, steps=sources, open_items=open_items, required_secrets=secrets,
        required_connections=connections, warnings=warnings, review=tuple(str(a.id) for a in context.agents),
        bound_secrets=tuple(BoundSecret(reference=r, used_by=u) for r, u in bound.items()),
        email_inputs=email_inputs,
    )
    return ImportBundle(
        source=context.source, workflows=tuple(workflows), agents=tuple(context.agents),
        suggested=tuple(context.suggested), report=report,
    )


def _walk(steps: Iterable[Any]) -> Iterable[Any]:
    for step in steps:
        yield step
        body = getattr(step, "body", None)
        yield from _walk(body.steps if body is not None else getattr(step, "branches", ()))

