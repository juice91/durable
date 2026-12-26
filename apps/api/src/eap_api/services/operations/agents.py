"""`agent.publish`: make an agent's draft the live version (design: "Studio operations as cards", section 3).

The card is read through `AgentService` with the proposer's rights: what changes from the live version to the draft, who
it affects, what it newly grants and what it widens. Approving publishes exactly the draft the card showed, as the
approver: the service holds the publish to the draft's hash (`changed_since_approval` when it moved), and a card that
would hand the Bot more reach (the tools that manage workflows or propose operations, a looser `change_approval`) is for a
person in Studio, not for a card."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict

from eap_api.services.agent_grants import PublishGrants
from eap_api.services.errors import Conflict
from eap_api.services.operations.card import bounded_name, spec_changes_for_card, studio_target
from eap_api.services.operations.registry import Facts, NeedsStudio, Outcome, OperationContext
from eap_api.version_diff import instructions_diff
from eap_schemas.operations import MAX_LINES

ARCHIVED = "archived"
NOTHING_TO_PUBLISH = "nothing_to_publish"
SELF_TARGET = "self_target"
CHANGED_SINCE_APPROVAL = "changed_since_approval"
MISSING_BINDING = "missing_binding"

# Tools that give a Bot more reach over the platform: a card cannot hand them out (decision P2: tier 3 comes later).
REACH_TOOLS = frozenset({"operations.propose", "workflows.manage"})
VIEWER_GRANT_KEYS = ("can_approve", "message", "warnings")  # warnings: the card has them in `warnings`


def _capped(names: list[str]) -> tuple[str, ...]:
    """At most MAX_LINES lines: the rest are counted, so the card never fails to build on a wide draft."""
    if len(names) <= MAX_LINES:
        return tuple(names)
    return (*names[: MAX_LINES - 1], f"and {len(names) - MAX_LINES + 1} more")


class AgentPublishArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    agent_id: uuid.UUID


def _tools(spec: Mapping[str, Any] | None) -> set[str]:
    tools = (spec or {}).get("tools")
    return {t for t in tools if isinstance(t, str)} if isinstance(tools, (list, tuple)) else set()


def _change_approval(spec: Mapping[str, Any] | None) -> str:
    supervision = (spec or {}).get("supervision")
    value = supervision.get("change_approval") if isinstance(supervision, Mapping) else None
    return value if isinstance(value, str) else "every_change"


def _instructions(spec: Mapping[str, Any] | None) -> str:
    value = (spec or {}).get("instructions")
    return value if isinstance(value, str) else ""


class AgentPublish:
    id = "agent.publish"
    tier = 2
    summary = "Publish an agent's draft as its next version: live for every run of the agent."
    args = AgentPublishArgs
    inputs: tuple = ()
    self_only = False

    def describe(self, ctx: OperationContext, args: AgentPublishArgs) -> Facts:
        agents = ctx.services.agents()
        view = agents.publish_view(ctx.tenant_id, args.agent_id)  # the proposer may read it, else not found
        name = bounded_name(view.name)
        target = studio_target("agent", str(args.agent_id), name)
        if ctx.agent_id == str(args.agent_id):
            raise Conflict("a Bot does not publish its own definition", code=SELF_TARGET)
        if view.archived:
            raise Conflict("the agent is archived; a person unarchives it in Studio first", code=ARCHIVED)
        if view.draft is None or view.unchanged:
            raise Conflict("the draft is the live version already: there is nothing to publish", code=NOTHING_TO_PUBLISH)
        self._refuse_wider_reach(view, target.studio_url)
        warnings = agents.publish_preview(ctx.tenant_id, args.agent_id)  # a draft the platform refuses is refused here
        changes, truncated = spec_changes_for_card(view.latest_spec, view.draft)
        effects = ["live for every run of this agent"]
        workflows = agents.referencing_workflow_count(ctx.tenant_id, args.agent_id)
        if workflows:
            effects.append(
                f"{workflows} published workflow runs this agent" if workflows == 1
                else f"{workflows} published workflows run this agent")
        effects.append("costs model calls on every run")
        before, after = _instructions(view.latest_spec), _instructions(view.draft)
        if before != after:
            lines = instructions_diff(before, after)
            added = sum(1 for line in lines if line["op"] == "added")
            removed = sum(1 for line in lines if line["op"] == "removed")
            effects.append(f"instructions: {added} lines added, {removed} removed")
        plan = self._plan(ctx, view.draft, args)
        version = (view.latest_version or 0) + 1
        return Facts(
            title=f"Publish agent '{name}' as version {version}",
            target=target,
            changes=changes,
            changes_truncated=truncated,
            effects=tuple(effects),
            grants=None if not plan else {k: v for k, v in plan.to_json().items() if k not in VIEWER_GRANT_KEYS},
            widens=_capped(sorted(_tools(view.draft) - _tools(view.latest_spec))),
            warnings=tuple(warnings),
            undo=(
                f"restore version {view.latest_version} (a person does it in Studio)"
                if view.latest_version is not None else "a person archives the agent in Studio"
            ),
            needs=("publish on the agent; an admin when it newly uses a server or secret",),
        )

    def subject(self, ctx: OperationContext, args: AgentPublishArgs) -> dict[str, Any]:
        view = ctx.services.agents().publish_view(ctx.tenant_id, args.agent_id)
        return {
            "agent_id": str(args.agent_id), "revision": view.revision, "draft_hash": view.binding,
            "latest_version": view.latest_version,
        }

    def authorize(self, ctx: OperationContext, args: AgentPublishArgs) -> None:
        ctx.services.agents().require_publishable(ctx.tenant_id, args.agent_id)

    def grant_plans(self, ctx: OperationContext, args: AgentPublishArgs) -> Iterator[PublishGrants]:
        """What publishing would newly grant, with this context's `Access` (the approver's can say whether they may)."""
        view = ctx.services.agents().publish_view(ctx.tenant_id, args.agent_id)
        plan = self._plan(ctx, view.draft, args)
        if plan:
            yield plan

    def execute(self, ctx: OperationContext, actor: str, args: AgentPublishArgs, inputs: Mapping[str, Any]) -> Outcome:
        shown = (ctx.subject or {}).get("draft_hash")
        if not isinstance(shown, str):  # no draft was shown: never publish whatever is there
            return Outcome("failed", MISSING_BINDING, "the card did not show a draft")
        version, _ = ctx.services.agents().publish(
            ctx.tenant_id, actor, args.agent_id, expected_draft_hash=shown,
            created_via=f"agent:{ctx.agent_id}:{ctx.run_id}",
        )
        warnings = len(version.get("warnings") or [])
        message = f"version {version['version']} is live" + (f", with {warnings} warning(s)" if warnings else "")
        return Outcome("succeeded", None, message, {"agent_id": str(args.agent_id), "version": int(version["version"])})

    @staticmethod
    def _plan(ctx: OperationContext, draft: Mapping[str, Any] | None, args: AgentPublishArgs) -> PublishGrants | None:
        return ctx.services.grants().plan("agent", str(args.agent_id), dict(draft) if draft is not None else None)

    @staticmethod
    def _refuse_wider_reach(view: Any, link: str | None) -> None:
        wider = (_tools(view.draft) - _tools(view.latest_spec)) & REACH_TOOLS
        loosens = _change_approval(view.draft) == "first_publish" and _change_approval(view.latest_spec) != "first_publish"
        if wider or loosens:
            raise NeedsStudio(link, "This change gives a Bot more reach over the platform, so a person publishes it in Studio.")
