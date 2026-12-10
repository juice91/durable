"""`workflow.archive`: take a workflow out of use (design: "Studio operations as cards", section 3).

The card says what the archive touches: the schedules it pauses (named), that new runs and schedules are refused, what
cannot be done until it is unarchived, and which published workflows call it. Approving archives it as the approver; a
workflow with queued or running runs is not archived (the service refuses, `runs_active`) and the card warned of it."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict

from eap_api.services.errors import Conflict
from eap_api.services.operations.card import bounded_name, studio_target
from eap_api.services.operations.registry import Facts, Outcome, OperationContext

ALREADY_ARCHIVED = "already_archived"
MAX_NAMED_SCHEDULES = 8


class WorkflowArchiveArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workflow_id: uuid.UUID


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


class WorkflowArchive:
    id = "workflow.archive"
    tier = 2
    summary = "Archive a workflow: it pauses the workflow's schedules and refuses new runs."
    args = WorkflowArchiveArgs
    inputs: tuple = ()
    self_only = False

    def describe(self, ctx: OperationContext, args: WorkflowArchiveArgs) -> Facts:
        view = ctx.services.workflows().archive_view(ctx.tenant_id, args.workflow_id)  # the proposer may read it
        name = bounded_name(view.name)
        if view.archived:
            raise Conflict("the workflow is archived already", code=ALREADY_ARCHIVED)
        effects: list[str] = []
        if view.schedules:
            effects.append(f"pauses {_plural(len(view.schedules), 'active schedule', 'active schedules')}")
            effects += [f"pauses schedule '{bounded_name(n)}'" for _, n in view.schedules[:MAX_NAMED_SCHEDULES]]
            if len(view.schedules) > MAX_NAMED_SCHEDULES:
                effects.append(f"and {len(view.schedules) - MAX_NAMED_SCHEDULES} more schedules")
        effects += ["refuses new runs and new schedules", "cannot be published or restored until unarchived"]
        if view.callers:
            effects.append(f"{_plural(len(view.callers), 'published workflow calls', 'published workflows call')} it")
            effects += [f"called by '{bounded_name(n)}'" for n in view.callers[:MAX_NAMED_SCHEDULES]]
        warnings = (
            (f"{_plural(view.active_runs, 'run is', 'runs are')} queued or running: the archive will be refused",)
            if view.active_runs else ()
        )
        return Facts(
            title=f"Archive workflow '{name}'",
            target=studio_target("workflow", str(args.workflow_id), name),
            effects=tuple(effects),
            warnings=warnings,
            undo="unarchive it in Studio",
            needs=("archive on the workflow",),
        )

    def subject(self, ctx: OperationContext, args: WorkflowArchiveArgs) -> dict[str, Any]:
        view = ctx.services.workflows().archive_view(ctx.tenant_id, args.workflow_id)
        return {
            "workflow_id": str(args.workflow_id), "revision": view.revision, "archived": view.archived,
            "schedules": sorted(i for i, _ in view.schedules),
        }

    def authorize(self, ctx: OperationContext, args: WorkflowArchiveArgs) -> None:
        ctx.access.require("archive", "workflow", str(args.workflow_id))

    def execute(self, ctx: OperationContext, actor: str, args: WorkflowArchiveArgs, inputs: Mapping[str, Any]) -> Outcome:
        body, _ = ctx.services.workflows().archive(ctx.tenant_id, str(args.workflow_id), True, force=False)
        paused = len(body.get("paused_schedules") or [])
        message = "the workflow is archived" + (f"; {_plural(paused, 'schedule is', 'schedules are')} paused" if paused else "")
        return Outcome("succeeded", None, message, {"workflow_id": str(args.workflow_id)})
