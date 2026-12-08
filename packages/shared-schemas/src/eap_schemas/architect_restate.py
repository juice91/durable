"""A stored workflow draft back in the Architect's restricted format (`eap_schemas.architect`), which the page's
workflow form edits: the reverse of `compile_workflow`.

Lossless or refused. The result is compiled again and compared with the draft, so a definition that says something
the format cannot is never opened in the form and then saved without it. What `compile_workflow` keeps from a draft
(its `permissions` and the limits the format has no field for) needs no place in the restated definition.

No I/O.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError

from eap_schemas.architect import (
    END,
    RETURN_TOOL_ID,
    Allowlist,
    AllowlistAgent,
    AllowlistMcpServer,
    AllowlistTool,
    AllowlistWorkflow,
    ArchitectWorkflowSpec,
    _prompt_input,
    compile_workflow,
    default_input_schema,
)
from eap_schemas.workflows import TODO_TOOL_ID, WorkflowSpec, drop_pins


def _refused(why: str) -> ValueError:
    return ValueError(f"not_editable: {why}")


def _placeholder(value: Any, previous: str | None, known: set[str]) -> str | None:
    """The placeholder that compiles to this `$ref`, else None."""
    if not (isinstance(value, dict) and set(value) == {"$ref"} and isinstance(value["$ref"], str)):
        return None
    path = value["$ref"].split(".")
    if path == ["input", "input"]:
        return "{{input}}"
    if len(path) == 3 and path[0] == "steps" and path[2] == "output":
        if path[1] == previous:
            return "{{previous}}"
        if path[1] in known:
            return f"{{{{steps.{path[1]}}}}}"
    return None


def _value(value: Any, previous: str | None, known: set[str]) -> Any:
    return _placeholder(value, previous, known) or value


def _params(values: Mapping[str, Any], previous: str | None, known: set[str]) -> dict[str, Any]:
    return {key: _value(value, previous, known) for key, value in values.items()}


def _prompt(value: Mapping[str, Any], previous: str | None, known: set[str]) -> str | None:
    """The prompt that compiles to this agent input, else None (the step then keeps its `input` object)."""
    candidate = value.get("instruction", value.get("prompt"))
    if not isinstance(candidate, str):
        candidate = _placeholder(candidate, previous, known)
    if not candidate or len(candidate) > 4000:
        return None
    try:
        return candidate if _prompt_input(candidate, previous, known) == dict(value) else None
    except ValueError:
        return None


class _Restater:
    def __init__(self, agents: Mapping[str, str], workflows: Mapping[str, str]) -> None:
        self.agents = agents
        self.workflows = workflows
        self.tools: set[str] = set()
        self.mcp: dict[str, set[str]] = {}

    def graph(
        self, steps: list[dict[str, Any]], previous: str | None, known: set[str]
    ) -> tuple[list[dict[str, Any]], str | None]:
        """The restated steps of one graph, and the step `{{previous}}` names after it (as the compiler tracks both)."""
        by_id = {step["id"]: step for step in steps}
        branches = {b for step in steps if step["type"] == "parallel" for b in step["branches"]}
        items = [step for step in steps if step["id"] not in branches]
        out: list[dict[str, Any]] = []
        for i, step in enumerate(items):
            following = items[i + 1]["id"] if i + 1 < len(items) else None
            if step["type"] == "parallel":
                inside = [self.step(by_id[b], None, previous, known, branch=True) for b in step["branches"]]
                out.append({"kind": "parallel", "id": step["id"], "branches": inside})
                known.update(step["branches"])
                previous = None
                continue
            out.append(self.step(step, following, previous, known))
            if step["type"] == "branch":
                previous = None
                continue
            known.add(step["id"])
            if step["type"] not in ("sleep", "approval"):
                previous = step["id"]
        return out, previous

    def step(
        self, step: dict[str, Any], following: str | None, previous: str | None, known: set[str], *,
        branch: bool = False,
    ) -> dict[str, Any]:
        kind, step_id = step["type"], step["id"]
        out: dict[str, Any] = {"kind": kind, "id": step_id}
        if kind == "branch":
            return {**out, "cases": step["cases"], "default": step["default"]}
        if kind == "agent":
            slug = self.agents.get(step["agent_id"])
            if slug is None:
                raise _refused(f"the draft's step '{step_id}' runs an agent the Architect has no id for")
            if step.get("version") is not None:
                raise _refused(f"the draft's step '{step_id}' pins an agent version")
            prompt = _prompt(step["input"], previous, known)
            out["agent"] = slug
            out.update({"input": step["input"]} if prompt is None else {"prompt": prompt})
        elif kind == "tool" and step["tool_id"] == TODO_TOOL_ID:
            out = {**step["input"], "kind": "todo", "id": step_id}
        elif kind == "tool":
            self.tools.add(step["tool_id"])
            out.update(tool=step["tool_id"], params=_params(step["input"], previous, known))
        elif kind == "mcp_tool":
            if step.get("server") is not None:
                self.mcp.setdefault(step["server"], set()).add(step["tool"])
                out["server"] = step["server"]
            out.update(tool=step["tool"], params=_params(step["input"], previous, known))
        elif kind == "workflow":
            child = self.workflows.get(step["workflow_id"])
            if child is None:
                raise _refused(f"the draft's step '{step_id}' runs a workflow that no longer exists")
            out.update(workflow=child, params=_params(step["input"], previous, known))
            if step.get("version") is not None:
                out["version"] = step["version"]
        elif kind == "sleep":
            out.update(_params({k: step[k] for k in ("duration", "until") if step.get(k) is not None}, previous, known))
        elif kind in ("approval", "input"):
            out["prompt"] = step["prompt"]
            out.update(_params({k: step[k] for k in ("timeout", "deadline") if step.get(k) is not None}, previous, known))
            out.update({k: step[k] for k in ("resume_schema", "default_data") if step.get(k) is not None})
        elif kind in ("foreach", "loop"):
            self.loop(step, out, previous, known)
        else:
            raise _refused(f"the draft's step '{step_id}' is of a kind the form has no fields for ({kind})")
        if step.get("on_error") not in (None, "fail"):
            out["on_error"] = step["on_error"]
        if kind in ("approval", "input", "workflow"):
            if step.get("on_timeout") not in (None, "fail"):
                out["on_timeout"] = step["on_timeout"]
            if step.get("timeout_next") is not None:
                out["timeout_next"] = step["timeout_next"]
            if kind == "workflow":
                out.update(_params({k: step[k] for k in ("timeout", "deadline") if step.get(k) is not None},
                                   previous, known))
        if not branch:
            returns = kind == "tool" and step["tool_id"] == RETURN_TOOL_ID
            if step.get("next") != (None if returns else following):
                out["next"] = step.get("next") or END
        return out

    def loop(self, step: dict[str, Any], out: dict[str, Any], previous: str | None, known: set[str]) -> None:
        inside = set(known)
        body_steps, last = self.graph(step["body"]["steps"], None, inside)
        body: dict[str, Any] = {"steps": body_steps}
        if step["body"]["start"] != body_steps[0]["id"]:
            body["start"] = step["body"]["start"]
        if step["type"] == "foreach":
            out.update(items=_value(step["items"], previous, known), max_items=step["max_items"],
                       concurrency=step["concurrency"], on_item_error=step["on_item_error"], body=body)
            return
        out.update({k: step[k] for k in ("while", "until") if step.get(k) is not None})
        out.update(max_iterations=step["max_iterations"], on_max_iterations=step["on_max_iterations"], body=body)
        if step.get("state") is not None:
            out["state"] = _params(step["state"], previous, known)
        if step.get("carry") is not None:
            out["carry"] = _params(step["carry"], last, inside)


def _by_id(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Steps in id order at every depth: what a definition does does not depend on the order it lists them in."""
    out = []
    for step in sorted(steps, key=lambda s: s["id"]):
        if step.get("body"):
            step = {**step, "body": {**step["body"], "steps": _by_id(step["body"]["steps"])}}
        out.append(step)
    return out


def restate_workflow(
    stored: Mapping[str, Any], *, slug: str, agents: Mapping[str, str], workflows: Mapping[str, str]
) -> dict[str, Any]:
    """The restricted definition (`ArchitectWorkflowSpec` as JSON, optional fields left out) of a stored draft.
    `slug` is the definition's id; `agents` and `workflows` map row ids to the ids the format names them by.
    Raises ValueError("not_editable: <why>") when the format cannot say what the draft says."""
    try:
        spec = WorkflowSpec.model_validate(dict(stored))
    except ValidationError:
        raise _refused("the draft is not a valid workflow") from None
    data = spec.model_dump(mode="json")
    drop_pins(data["steps"])  # publish writes them; the format has no field for them
    # The format starts at its first step.
    steps = sorted(data["steps"], key=lambda step: step["id"] != data["start"])
    restater = _Restater(agents, workflows)
    out: dict[str, Any] = {"name": data["name"], "id": slug, "description": data.get("description", "")}
    schema = data["input_schema"]
    described = ((schema.get("properties") or {}).get("input") or {}).get("description")
    if isinstance(described, str) and schema == default_input_schema(described):
        out["input_description"] = described
    else:
        out["input_schema"] = schema
    if data.get("output_schema") is not None:
        out["output_schema"] = data["output_schema"]
    duration = (data.get("limits") or {}).get("max_run_duration")
    if duration is not None:
        out["max_run_duration"] = duration
    out["steps"], _last = restater.graph(steps, None, set())

    offered = Allowlist(
        tools=tuple(AllowlistTool(id=t, title=t, description=t) for t in sorted(restater.tools)),
        mcp_servers=tuple(
            AllowlistMcpServer(id=n, name=n, tools=tuple(sorted(t))) for n, t in sorted(restater.mcp.items())
        ),
        agents=tuple(AllowlistAgent(id=s, name=s, row_id=row) for row, s in agents.items()),
        workflows=tuple(AllowlistWorkflow(id=i, name=i, published_version=1, row_id=row) for row, i in workflows.items()),
    )
    try:
        again = compile_workflow(ArchitectWorkflowSpec.model_validate(out), offered, data).model_dump(mode="json")
    except ValidationError as exc:
        problems = "; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors())
        raise _refused(f"the draft is outside what the form writes: {problems}") from None
    except ValueError as exc:
        raise _refused(f"the draft is outside what the form writes: {exc}") from None
    if {**again, "steps": _by_id(again["steps"])} != {**data, "steps": _by_id(data["steps"])}:
        saved = {s["id"]: s for s in again["steps"]}
        differ = [s["id"] for s in data["steps"] if saved.get(s["id"]) != s]
        differ += [k for k in data if k != "steps" and data[k] != again.get(k)]
        raise _refused(f"the draft sets things the form has no fields for ({', '.join(differ) or 'steps'})")
    return out


__all__ = ["restate_workflow"]
