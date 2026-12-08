"""The built-in workflow templates: their file format and the rules about them that need no platform.

A template is one JSON file (`examples/workflows/templates/<id>.json`): agents and a workflow in the Architect formats,
what a person must set up, suggested triggers and an eval suite. Using a template makes drafts; publishing, secrets,
schedules and webhook triggers stay a person's decisions. The shipping rules are tests
(`run_store_tests/test_workflow_templates.py`, `worker_tests/test_workflow_templates_e2e.py`).

The only I/O is `load_templates`, which reads the directory it is given.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

from eap_schemas.architect import (
    AGENT_ID_PATTERN,
    Allowlist,
    AllowlistAgent,
    AllowlistTool,
    ArchitectAgentSpec,
    ArchitectWorkflowSpec,
    compile_workflow,
    offer_tool,
    walk_architect_steps,
)
from eap_schemas.evals import EvaluatorSpec
from eap_schemas.http_request import HTTP_TOOL_IDS
from eap_schemas.tools import TOOL_DECLARATIONS
from eap_schemas.workflows import (
    ApprovalStep,
    BranchStep,
    Condition,
    ForeachStep,
    McpToolStep,
    LoopStep,
    SubWorkflowStep,
    ToolStep,
    WorkflowSpec,
    step_targets,
    walk_steps,
)

LICENCE_HEADER = "Written by the Durable authors. Licensed under the Apache License 2.0, as the rest of this repository."
HTTP_TOOL = "http.request"
DRY_RUN_REF = "input.dry"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TemplateSecret(_Model):
    name: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    purpose: str = Field(min_length=1, max_length=300)


class TemplateNeeds(_Model):
    """What a person must provide before the workflow can really run."""

    secrets: tuple[TemplateSecret, ...] = ()


class ScheduleSuggestion(_Model):
    kind: Literal["schedule"] = "schedule"
    cron: str = Field(min_length=1, max_length=100)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    input: dict[str, Any]


class WebhookSuggestion(_Model):
    """An inbound webhook trigger a person may create: the signature preset, the payload it takes and the mapping to
    the workflow input (docs/webhooks.md)."""

    kind: Literal["webhook"] = "webhook"
    preset: Literal["github", "standard_webhooks", "custom"]
    payload_schema: dict[str, Any]
    input_map: dict[str, Any]
    sample_payload: dict[str, Any]


TemplateTrigger = Annotated[Union[ScheduleSuggestion, WebhookSuggestion], Field(discriminator="kind")]


class TemplateEvalCase(_Model):
    name: str = Field(min_length=1, max_length=100)
    input: dict[str, Any]
    expected_output: Any = None
    evaluators: tuple[EvaluatorSpec, ...] = Field(default=(), max_length=5)


class TemplateEval(_Model):
    evaluators: tuple[EvaluatorSpec, ...] = Field(default=(), max_length=10)
    cases: tuple[TemplateEvalCase, ...] = Field(min_length=1, max_length=20)


class WorkflowTemplate(_Model):
    id: str = Field(pattern=AGENT_ID_PATTERN.pattern)
    wave: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=80)
    summary: str = Field(min_length=1, max_length=300)
    shows: tuple[str, ...] = Field(min_length=1, max_length=8)
    licence: str
    needs: TemplateNeeds = Field(default_factory=TemplateNeeds)
    setup: tuple[str, ...] = Field(default=(), max_length=12)  # what to change or create, one sentence each
    triggers: tuple[TemplateTrigger, ...] = ()
    sample_input: dict[str, Any]
    agents: tuple[ArchitectAgentSpec, ...] = Field(default=(), max_length=8)
    workflow: ArchitectWorkflowSpec
    eval: TemplateEval

    @model_validator(mode="after")
    def _consistent(self) -> "WorkflowTemplate":
        ids = [agent.id for agent in self.agents]
        if None in ids or len(set(ids)) != len(ids):
            raise ValueError("every template agent needs its own id")
        used = {step.agent for step in walk_architect_steps(self.workflow.steps) if getattr(step, "agent", None)}
        if used != set(ids):
            raise ValueError(f"the workflow's agents {sorted(used)} are not the template's agents {sorted(ids)}")
        if self.workflow.id != self.id:
            raise ValueError("the workflow's id is the template's id")
        return self

    def tool_ids(self) -> tuple[str, ...]:
        """The built-in tools the workflow's steps call, and any its agents are granted."""
        used = {step.tool for step in walk_architect_steps(self.workflow.steps) if getattr(step, "tool", None)}
        used.update(tool for agent in self.agents for tool in agent.tools)
        return tuple(sorted(used))


def load_templates(directory: str | Path) -> tuple[WorkflowTemplate, ...]:
    """Every `<id>.json` of `directory`, by id. A file that is not a template, or not named by its id, is an error."""
    found = []
    for path in sorted(Path(directory).glob("*.json")):
        template = WorkflowTemplate.model_validate(json.loads(path.read_text(encoding="utf-8")))
        if template.id != path.stem:
            raise ValueError(f"{path.name} holds the template {template.id!r}")
        found.append(template)
    return tuple(found)


def with_agent_ids(workflow: ArchitectWorkflowSpec, ids: Mapping[str, str]) -> ArchitectWorkflowSpec:
    """The workflow with each agent step's agent renamed by `ids` (the slugs the saved agents were given)."""

    def rename(step: dict[str, Any]) -> None:
        if isinstance(step.get("agent"), str):
            step["agent"] = ids[step["agent"]]
        for inner in (*(step.get("branches") or ()), *((step.get("body") or {}).get("steps") or ())):
            rename(inner)

    data = workflow.model_dump(mode="json")
    for step in data["steps"]:
        rename(step)
    return ArchitectWorkflowSpec.model_validate(data)


def compile_template(template: WorkflowTemplate) -> WorkflowSpec:
    """The workflow as the platform would store it, against stand-in agent rows and every tool a created workflow may
    use: what the template's own checks read. A tenant's save compiles it against that tenant's allowlist."""
    tools: list[AllowlistTool] = []
    for declaration in TOOL_DECLARATIONS.values():
        offered = offer_tool(declaration.id, declaration.title, declaration.description,
                             side_effect=declaration.side_effect)
        if offered is not None:
            tools.append(offered)
    agents = tuple(  # stand-in row ids, the same for the same template: no agent row is named
        AllowlistAgent(id=agent.id, name=agent.name, row_id=str(uuid.UUID(int=number)))
        for number, agent in enumerate(template.agents, start=1)
    )
    return compile_workflow(template.workflow, Allowlist(tools=tuple(tools), agents=agents))


# ------------------------------------------------------------------------------------------- side effects


def _acts(step: Any) -> bool:
    """Whether a step may change something outside the run: a child workflow, or a tool with a side effect (an
    `http.request` whose method is the literal GET only reads)."""
    if isinstance(step, SubWorkflowStep):
        return True
    if isinstance(step, McpToolStep):
        return step.pin is None or not step.pin.read_only  # unknown until publish read the tool
    if not isinstance(step, ToolStep):
        return False
    declaration = TOOL_DECLARATIONS.get(step.tool_id)
    if declaration is None or not declaration.side_effect:
        return declaration is None
    return not (step.tool_id in HTTP_TOOL_IDS and step.input.get("method") == "GET")


def side_effect_steps(spec: WorkflowSpec) -> list[str]:
    return [step.id for _, step in walk_steps(spec.steps) if _acts(step)]


def _is_dry_run_case(condition: Any) -> bool:
    return (
        isinstance(condition, Condition) and condition.op == "eq" and condition.right is True
        and condition.left == {"$ref": DRY_RUN_REF}
    )


def _edges(step: Any, held: bool) -> list[tuple[str, bool]]:
    """Where `step` hands over, and whether a side effect there is held back, given whether it already was."""
    if isinstance(step, BranchStep):
        out: list[tuple[str, bool]] = []
        passed_dry_case = False
        for case in step.cases:
            out.append((case.next, held or passed_dry_case))
            # a later case, and the default, is only reached when the run is not a dry run
            passed_dry_case = passed_dry_case or _is_dry_run_case(case.when)
        out.append((step.default, held or passed_dry_case))
        return out
    if isinstance(step, ApprovalStep):
        out = [] if step.next is None else [(step.next, held or step.on_timeout != "approve")]
        if step.timeout_next is not None:  # nobody approved
            out.append((step.timeout_next, held))
        return out
    return [(target, held) for target in step_targets(step)]


def _unguarded(steps: tuple[Any, ...], start: str, held_at_start: bool) -> list[str]:
    by_id = {step.id: step for step in steps}
    held = {step.id: True for step in steps}  # on every path so far; lowered until nothing changes
    held[start] = held_at_start
    changed = True
    while changed:
        changed = False
        for step in steps:
            for target, value in _edges(step, held[step.id]):
                if held[target] and not value:
                    held[target], changed = False, True
    found: list[str] = []
    for step in by_id.values():
        if _acts(step) and not held[step.id]:
            found.append(step.id)
        if isinstance(step, (ForeachStep, LoopStep)):
            found += _unguarded(step.body.steps, step.body.start, held[step.id])
    return found


def unguarded_side_effects(spec: WorkflowSpec) -> list[str]:
    """The steps that may change something outside the run on some path that passed neither an approval (that does not
    approve itself at its deadline) nor the dry-run gate (`input.dry` equal to true goes elsewhere)."""
    return _unguarded(spec.steps, spec.start, False)


__all__ = [
    "LICENCE_HEADER",
    "ScheduleSuggestion",
    "TemplateEval",
    "TemplateEvalCase",
    "TemplateNeeds",
    "TemplateSecret",
    "TemplateTrigger",
    "WebhookSuggestion",
    "WorkflowTemplate",
    "compile_template",
    "load_templates",
    "side_effect_steps",
    "unguarded_side_effects",
    "with_agent_ids",
]
