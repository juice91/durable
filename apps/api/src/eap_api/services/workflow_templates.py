"""The built-in workflow templates: list them, show one, and use one.

Using a template makes **drafts**: its agents, its workflow and its eval suite, through the same services a person's own
save goes through (the Architect's compile and allowlist, authorisation, the eval service). Nothing is published,
scheduled or triggered, and no secret is created: the template says what it still needs. The templates are files of the
repository (`examples/workflows/templates`, packaged with the image).
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

from sqlalchemy.engine import Connection

from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.services.architect import ArchitectService, DraftSet
from eap_api.services.errors import Conflict, InvalidInput, NotFound
from eap_api.services.evals import EvalService
from eap_schemas.architect import Allowlist
from eap_schemas.workflow_templates import WorkflowTemplate, load_templates

TEMPLATES_RELATIVE_PATH = "examples/workflows/templates"


def default_templates_directory() -> Path:
    """The templates of this checkout (the image holds the same tree)."""
    return Path(__file__).resolve().parents[5] / TEMPLATES_RELATIVE_PATH


@functools.lru_cache(maxsize=4)
def _templates(directory: Path) -> dict[str, WorkflowTemplate]:
    return {template.id: template for template in load_templates(directory)}


def _missing(template: WorkflowTemplate, allowlist: Allowlist, model: str | None) -> list[str]:
    """What this tenant lacks to take the template: `tool:<id>` for a tool that is off, `model` when a template with
    agents has no model to give them."""
    offered = {tool.id for tool in allowlist.tools}
    missing = [f"tool:{tool_id}" for tool_id in template.tool_ids() if tool_id not in offered]
    if template.agents and model is None and allowlist.default_model is None:
        missing.append("model")
    return missing


def _summary(template: WorkflowTemplate, missing: list[str]) -> dict[str, Any]:
    return {
        "id": template.id, "wave": template.wave, "title": template.title, "summary": template.summary,
        "shows": list(template.shows), "secrets": [s.model_dump() for s in template.needs.secrets],
        "tools": list(template.tool_ids()), "available": not missing, "missing": missing,
    }


class WorkflowTemplateService(AccessBound):
    def __init__(
        self, architect: ArchitectService, evals: EvalService, access: Access | None = None,
        directory: Path | None = None,
    ) -> None:
        self._architect, self._evals, self._access = architect, evals, access
        self._directory = directory or default_templates_directory()

    def _get(self, template_id: str) -> WorkflowTemplate:
        found = _templates(self._directory).get(template_id)
        if found is None:
            raise NotFound("No workflow template has that id.", code="template_not_found")
        return found

    def _allowlist(self, tenant_id: str) -> Allowlist:
        return self._architect.build_allowlist(tenant_id, mcp_servers=set())

    def list(self, tenant_id: str) -> dict[str, Any]:
        allowlist = self._allowlist(tenant_id)
        return {"items": [
            _summary(template, _missing(template, allowlist, None))
            for template in _templates(self._directory).values()
        ]}

    def get(self, tenant_id: str, template_id: str) -> dict[str, Any]:
        template = self._get(template_id)
        body = _summary(template, _missing(template, self._allowlist(tenant_id), None))
        full = template.model_dump(mode="json")
        return {**body, **{key: full[key] for key in (
            "licence", "setup", "triggers", "sample_input", "agents", "workflow", "eval")}}

    def use(self, tenant_id: str, template_id: str, model: str | None) -> dict[str, Any]:
        """Copy the template into the tenant as drafts and its eval suite, in one transaction; each definition gets a
        new id, so nothing existing is touched."""
        template = self._get(template_id)
        acl.require(self._access, "create", "workflow", None)
        if template.agents:
            acl.require(self._access, "create", "agent", None)
        allowlist = self._allowlist(tenant_id)
        if model is not None and model not in {m.id for m in allowlist.models}:
            raise InvalidInput(f"The model {model!r} is not allowed on this platform.", code="model_not_allowed")
        missing = _missing(template, allowlist, model)
        if missing:
            raise Conflict(
                f"This platform cannot take the template: it lacks {', '.join(missing)}.", code="template_unavailable")

        def starter_checks(conn: Connection, made: DraftSet) -> None:
            cases: list[dict[str, Any]] = []
            for case in template.eval.cases:
                body: dict[str, Any] = {
                    "name": case.name, "input": json.dumps(case.input),
                    "evaluators": [e.model_dump(mode="json") for e in case.evaluators],
                }
                if case.expected_output is not None:
                    body["expected_output"] = case.expected_output
                cases.append(body)
            suites.append(self._evals.add_starter_suite(
                conn, tenant_id, made.workflows[0].row_id, name=f"{template.title}: starter checks",
                description="The checks that came with the template.", evaluators=list(template.eval.evaluators),
                cases=cases,
            ))

        suites: list[str] = []
        made = self._architect.create_drafts(
            tenant_id, [a.model_copy(update={"model": model or a.model}) for a in template.agents],
            [template.workflow], also=starter_checks,
        )
        workflow = made.workflows[0]
        return {
            "template_id": template.id, "workflow_id": workflow.row_id, "slug": workflow.slug,
            "name": template.title,
            "agents": [{"template_id": a.source_id, "id": a.slug, "agent_id": a.row_id, "name": a.name}
                       for a in made.agents],
            "eval_suite_id": suites[0],
            "secrets": [s.model_dump() for s in template.needs.secrets], "setup": list(template.setup),
        }
