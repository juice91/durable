"""The draft agents a workflow publish takes with it (`publish_agents`), and what an approval of such a publish covers.

Two services read the same facts: the agent workflow tools (services.agent_workflows), which put the publish on an
approval card and later act on it, and the approvals service, which checks the person who decides that card. What an
approval covers is `publish_subject`: the workflow's draft and each of those agents' drafts."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from eap_api.models import AgentModel
from eap_run_store.workflow_checks import agents_to_publish
from eap_schemas.workflows import WorkflowSpec

_BOOL = TypeAdapter(bool)


@dataclass(frozen=True)
class AgentDraft:
    agent_id: str
    slug: str | None
    name: str
    draft_spec: dict[str, Any] | None

    @property
    def label(self) -> str:
        return f"{self.name!r} ({self.slug or self.agent_id})"


def content_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def publish_subject(workflow_draft: Any, agents: Sequence[AgentDraft]) -> str:
    return content_hash({"workflow": workflow_draft, "agents": sorted([a.agent_id, a.draft_spec] for a in agents)})


def wants_agents(args: dict[str, Any]) -> bool:
    """`publish_agents` of a tool call's recorded arguments, read as the call's own validation reads it."""
    try:
        return _BOOL.validate_python(args.get("publish_agents", False))
    except ValidationError:
        return False  # the call is refused


def agent_drafts_to_publish(db: Session, tenant_id: str, workflow_draft: Any) -> list[AgentDraft]:
    """The agents Studio's "Publish these agents too" publishes with this draft (`agents_to_publish`), in publish order,
    each with its draft as it is now; none for a draft that does not validate (its publish is refused)."""
    try:
        spec = WorkflowSpec.model_validate(workflow_draft)
    except ValidationError:
        return []
    found = []
    for agent in agents_to_publish(db.connection(), spec, tenant_id):
        draft = db.scalar(select(AgentModel.draft_spec).where(  # a column read: never a session-cached row
            AgentModel.tenant_id == tenant_id, AgentModel.id == agent["agent_id"]))
        found.append(AgentDraft(agent["agent_id"], agent["slug"], agent["name"], draft))
    return found
