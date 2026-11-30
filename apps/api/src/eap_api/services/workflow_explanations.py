"""AI explanation of a published workflow: the logic behind `GET` and `POST /workflows/{id}/explanation`.

One run of the built-in "workflow-explainer" agent (seeded on first use like the scorer suggester, with the
Architect's ranked default model) reads one published version's spec and answers in plain language:
`{summary, inputs: [{name, meaning}], outcomes: [{status, meaning}], steps: [{id, note}]}`. The answer is
validated, cut to its caps and stored per (tenant, workflow, version, locale) in `workflow_explanations`; a
version is immutable, so a stored explanation never goes stale. It describes the published version and
changes nothing; a draft has no explanation.

- `GET ?version=<n>&locale=zh-TW|en`: the stored explanation (version default: latest). 404
  `explanation_missing` when none is stored yet, 404 `version_not_found`.
- `POST {version?, locale?, refresh?}`: runs the helper (up to 90 s) and stores the answer; with a stored
  explanation and `refresh` false it answers with that one and runs nothing.

200 `{workflow_id, version, locale, model, created_at, summary, inputs, outcomes, steps}`. Errors: 404, 409
`no_model`, 422 (body; `explanation_invalid` when the answer is not shaped as asked), 502
`explanation_failed`, 504 `explanation_timeout`.

What the helper sees is bounded and redacted: the version's spec, for each tool step the tool's title and
description, for each agent step the agent's name and the first 300 graphemes of its instructions. Never
secrets' values, memory, knowledge-base content, run data or other tenants.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Protocol

import anyio
import anyio.to_thread
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound

from eap_api.models import AgentModel, AgentVersionModel
from eap_api.workflows.models import WorkflowExplanationModel, WorkflowModel, WorkflowVersionModel
from eap_observability.redaction import redact
from eap_run_store.definition_errors import DefinitionError, refuse
from eap_schemas.tools import TOOL_DECLARATIONS
from eap_schemas.workflow_explanations import (
    INSTRUCTION_EXCERPT,
    clip_graphemes,
    finalize_explanation,
)

WORKFLOW_NOT_FOUND = "Workflow not found"
MAX_PROMPT_CHARS = 90000
MAX_TOOL_TEXT = 240
LOCALE_NAMES = {"zh-TW": "zh-TW (Traditional Chinese, 繁體中文; formal, clear wording)", "en": "en (plain English)"}

_RELABEL = {"draft_failed": "explanation_failed", "draft_timeout": "explanation_timeout", "draft_invalid": "explanation_invalid"}


class ExplainerPorts(Protocol):
    """What the caller supplies: the explainer agent and one run of it."""

    def ensure_explainer(self, tenant_id: str, user_id: str) -> str:
        """The tenant's explainer agent id, seeding the agent when missing. Raises 409 `no_model` when no model
        is available."""

    async def run_drafter(
        self, explainer_id: str, prompt: str
    ) -> tuple[dict[str, Any], list[str], str, str, str | None]:
        """One run of the agent and its answer: `(parsed object, assumptions, raw, run_id, model)`."""


# ------------------------------------------------------------------------------------ the prompt


def _step_nodes(steps: Any) -> list[dict[str, Any]]:
    """Every step dict at every depth, in spec order."""
    out: list[dict[str, Any]] = []
    for step in steps if isinstance(steps, list) else []:
        if isinstance(step, dict):
            out.append(step)
            body = step.get("body")
            if isinstance(body, dict):
                out.extend(_step_nodes(body.get("steps")))
    return out


def step_ids(spec: dict[str, Any]) -> set[str]:
    return {str(s["id"]) for s in _step_nodes(spec.get("steps")) if "id" in s}


def _one_line(value: str, limit: int) -> str:
    return clip_graphemes(" ".join(value.split()), limit)


def _present(row: WorkflowExplanationModel) -> dict[str, Any]:
    created: datetime = row.created_at
    return {
        "workflow_id": row.workflow_id, "version": row.version, "locale": row.locale, "model": row.model,
        "created_at": created.isoformat(), **row.body,
    }


class WorkflowExplanationService(AccessBound):
    """An explanation is a reading of the workflow's published version, stored as a cache: `read` on the workflow for both
    the read and the generation (the role matrix has no separate right to ask for one; the cost is one model call)."""

    def __init__(self, session: Session, access: Access | None = None) -> None:
        self._db = session
        self._access = access  # None: no caller to check

    def build_prompt(self, tenant_id: str, spec: dict[str, Any], locale: str) -> str:
        """The explainer's input: the language, the redacted spec, the tools' titles and one-line descriptions,
        the agents' names and instruction excerpts."""
        db = self._db
        nodes = _step_nodes(spec.get("steps"))
        tool_lines: list[str] = []
        for tool_id in dict.fromkeys(str(n["tool_id"]) for n in nodes if n.get("type") == "tool" and n.get("tool_id")):
            declaration = TOOL_DECLARATIONS.get(tool_id)
            if declaration is None:
                tool_lines.append(f"- {tool_id}: (not in the platform catalogue)")
            else:
                tool_lines.append(f"- {tool_id}: {declaration.title}. {_one_line(declaration.description, MAX_TOOL_TEXT)}")
        agent_lines: list[str] = []
        for agent_id in dict.fromkeys(str(n["agent_id"]) for n in nodes if n.get("type") == "agent" and n.get("agent_id")):
            agent = db.query(AgentModel).filter(AgentModel.id == agent_id, AgentModel.tenant_id == tenant_id).first()
            if agent is None:
                agent_lines.append(f"- {agent_id}: (agent not found)")
                continue
            pinned = next((n.get("version") for n in nodes if str(n.get("agent_id")) == agent_id and n.get("version")), None)
            query = db.query(AgentVersionModel).filter(AgentVersionModel.agent_id == agent_id)
            version = (
                query.filter(AgentVersionModel.version == pinned).first()
                if pinned else query.order_by(AgentVersionModel.version.desc()).first()
            )
            instructions = ((version.spec if version else agent.draft_spec) or {}).get("instructions") or ""
            excerpt = json.dumps(clip_graphemes(instructions, INSTRUCTION_EXCERPT), ensure_ascii=False)
            agent_lines.append(f"- {agent_id}: name {json.dumps(agent.name, ensure_ascii=False)}, instructions start {excerpt}")
        spec_json = json.dumps(spec, ensure_ascii=False, sort_keys=True, default=str)
        prompt = "\n".join([
            f"Write in: {LOCALE_NAMES[locale]}", "", "--- Workflow spec (JSON) ---", spec_json, "",
            "--- Tools the steps call ---", *(tool_lines or ["(none)"]), "",
            "--- Agents the steps run ---", *(agent_lines or ["(none)"]),
        ])
        return redact(prompt, max_length=MAX_PROMPT_CHARS)

    def _version(self, workflow_id: uuid.UUID, tenant_id: str, number: int | None) -> WorkflowVersionModel:
        db = self._db
        if db.query(WorkflowModel.id).filter(WorkflowModel.id == str(workflow_id), WorkflowModel.tenant_id == tenant_id).first() is None:
            raise refuse(404, WORKFLOW_NOT_FOUND)
        query = db.query(WorkflowVersionModel).filter(
            WorkflowVersionModel.workflow_id == str(workflow_id), WorkflowVersionModel.tenant_id == tenant_id
        )
        row = query.filter(WorkflowVersionModel.version == number).first() if number else query.order_by(
            WorkflowVersionModel.version.desc()).first()
        if row is None:
            raise refuse(404, "That version is not published." if number else "The workflow has no published version.",
                         code="version_not_found")
        return row

    def _stored(self, tenant_id: str, workflow_id: uuid.UUID, version: int, locale: str) -> WorkflowExplanationModel | None:
        return (
            self._db.query(WorkflowExplanationModel)
            .filter(
                WorkflowExplanationModel.tenant_id == tenant_id, WorkflowExplanationModel.workflow_id == str(workflow_id),
                WorkflowExplanationModel.version == version, WorkflowExplanationModel.locale == locale,
            )
            .first()
        )

    def get(self, tenant_id: str, workflow_id: uuid.UUID, version: int | None, locale: str) -> dict[str, Any]:
        """The stored explanation of a published version (default: the latest), 404 `explanation_missing` when none."""
        acl.require(self._access, "read", "workflow", str(workflow_id))
        row = self._version(workflow_id, tenant_id, version)
        stored = self._stored(tenant_id, workflow_id, row.version, locale)
        if stored is None:
            raise refuse(404, "No explanation has been generated for this version yet.", code="explanation_missing")
        return _present(stored)

    async def explain(
        self, tenant_id: str, user_id: str, workflow_id: uuid.UUID, *, version: int | None, locale: str,
        refresh: bool, ports: ExplainerPorts,
    ) -> dict[str, Any]:
        """Generate (or, with a stored one and `refresh` false, return) the explanation of a published version."""
        prepared = await anyio.to_thread.run_sync(
            self._prepare, tenant_id, user_id, workflow_id, version, locale, refresh, ports
        )
        if isinstance(prepared, dict):
            return prepared
        spec, number, explainer_id, prompt = prepared
        try:
            parsed, _, raw, _, model = await ports.run_drafter(explainer_id, prompt)
        except DefinitionError as exc:
            if exc.code in _RELABEL:
                detail = exc.detail.replace("drafter", "workflow explainer").replace("definition", "explanation")
                raise type(exc)(detail, code=_RELABEL[exc.code], **exc.extra) from None
            raise
        return await anyio.to_thread.run_sync(
            self._store_answer, tenant_id, workflow_id, number, locale, spec, parsed, raw, model
        )

    def _prepare(
        self, tenant_id: str, user_id: str, workflow_id: uuid.UUID, version: int | None, locale: str,
        refresh: bool, ports: ExplainerPorts,
    ) -> dict[str, Any] | tuple[dict[str, Any], int, str, str]:
        """Everything before the explainer runs (blocking): the stored explanation, or `(spec, version, explainer
        agent id, prompt)`. It leaves no transaction open, so the wait for the run holds no connection."""
        try:
            return self._read_target(tenant_id, user_id, workflow_id, version, locale, refresh, ports)
        finally:
            self._db.close()

    def _read_target(
        self, tenant_id: str, user_id: str, workflow_id: uuid.UUID, version: int | None, locale: str,
        refresh: bool, ports: ExplainerPorts,
    ) -> dict[str, Any] | tuple[dict[str, Any], int, str, str]:
        acl.require(self._access, "read", "workflow", str(workflow_id))
        if version is not None and version < 1:
            raise refuse(422, "version must be 1 or more.", code="invalid_version")
        row = self._version(workflow_id, tenant_id, version)
        if not refresh:
            stored = self._stored(tenant_id, workflow_id, row.version, locale)
            if stored is not None:
                return _present(stored)
        spec: dict[str, Any] = row.spec
        number: int = row.version
        self._db.close()  # seeding takes its own connection
        explainer_id = ports.ensure_explainer(tenant_id, user_id)
        return spec, number, explainer_id, self.build_prompt(tenant_id, spec, locale)

    def _store_answer(
        self, tenant_id: str, workflow_id: uuid.UUID, version: int, locale: str, spec: dict[str, Any],
        parsed: dict[str, Any], raw: str, model: str | None,
    ) -> dict[str, Any]:
        """Validate the explainer's answer and store it (blocking)."""
        try:
            return self._upsert_answer(tenant_id, workflow_id, version, locale, spec, parsed, raw, model)
        finally:
            # Released here, not at the request's teardown: that needs a thread, and the threads may all be waiting
            # for this connection.
            self._db.close()

    def _upsert_answer(
        self, tenant_id: str, workflow_id: uuid.UUID, version: int, locale: str, spec: dict[str, Any],
        parsed: dict[str, Any], raw: str, model: str | None,
    ) -> dict[str, Any]:
        try:
            answer, dropped = finalize_explanation(parsed, step_ids(spec))
        except ValidationError as exc:
            raise refuse(422, "The workflow explainer's answer is not shaped as asked.", code="explanation_invalid",
                         raw=raw[:2000], problems=[f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()][:10]) from None
        values = {
            "id": str(uuid.uuid4()), "tenant_id": tenant_id, "workflow_id": str(workflow_id), "version": version,
            "locale": locale, "body": answer, "model": model,
        }
        statement = insert(WorkflowExplanationModel).values(**values).on_conflict_do_update(
            constraint="uq_workflow_explanations_version_locale",
            set_={"body": answer, "model": model, "created_at": datetime.now(timezone.utc)},
        )
        self._db.execute(statement)
        self._db.commit()
        stored = self._stored(tenant_id, workflow_id, version, locale)
        assert stored is not None
        self._db.refresh(stored)
        return {**_present(stored), "dropped": dropped}
