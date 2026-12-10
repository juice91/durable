"""`run.cancel`: stop a run and every run under it (design: "Studio operations as cards", section 3).

The entry reads the run through `RunCancelService` (the proposer's right to read it) and, when the card is approved,
asks the same service the cancel route asks, with the approver's `Access`. The run ends `failed` with `run_cancelled`
(or `needs_attention` when a side effect was still reserved); nothing here is a second way to cancel."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict

from eap_api.ports import TERMINAL_RUN_STATUSES, DefinitionError
from eap_api.services.errors import Conflict, NotFound, ServiceError
from eap_api.services.operations.card import bounded_name, studio_target
from eap_api.services.operations.registry import Facts, Outcome, OperationContext
from eap_api.services.run_cancel import ALREADY_ENDED_DETAIL

ALREADY_ENDED = "already_ended"
SELF_TARGET = "self_target"


# Names a run that already exists (looked up under the tenant), not an id the caller chooses for a new run, so any UUID
# version is right: scheduled, webhook and subscription runs have derived (version 5) ids and are runs to cancel.
ExistingRunId = uuid.UUID


class RunCancelArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: ExistingRunId


class RunCancel:
    id = "run.cancel"
    tier = 2
    summary = "Cancel a run: stops it and every run under it. It cannot be undone."
    args = RunCancelArgs
    inputs: tuple = ()
    self_only = False

    def describe(self, ctx: OperationContext, args: RunCancelArgs) -> Facts:
        service = ctx.services.run_cancel()
        try:
            run = service.inspect(ctx.tenant_id, args.run_id)  # not found, not cancellable, a child run
        except DefinitionError as exc:
            if exc.status_code == 404:
                raise NotFound("Run not found") from None
            raise
        if ctx.run_id is not None and str(args.run_id) in service.lineage(ctx.tenant_id, uuid.UUID(ctx.run_id)):
            raise Conflict("a Bot does not cancel its own run or the run it runs under", code=SELF_TARGET)
        if run["status"] in TERMINAL_RUN_STATUSES:
            raise Conflict("the run has already ended", code=ALREADY_ENDED)
        effects = ["stops the run and every run under it", f"the run is {run['display_status']}"]
        if run["display_status"] == "waiting_approval":
            effects.append("approvals it waits for are closed")
        name = self._name(ctx, run)
        return Facts(
            title=f"Cancel the run of '{name}'",
            target=studio_target("run", str(args.run_id), name),
            effects=tuple(effects),
            undo="cannot be undone",
            needs=("run on the workflow or agent the run belongs to",),
        )

    def subject(self, ctx: OperationContext, args: RunCancelArgs) -> dict[str, Any]:
        run = ctx.services.run_cancel().inspect(ctx.tenant_id, args.run_id)
        return {"run_id": str(args.run_id), "kind": run["kind"], "ended": run["status"] in TERMINAL_RUN_STATUSES}

    def authorize(self, ctx: OperationContext, args: RunCancelArgs) -> None:
        ctx.services.run_cancel().check(ctx.tenant_id, args.run_id)

    def execute(self, ctx: OperationContext, actor: str, args: RunCancelArgs, inputs: Mapping[str, Any]) -> Outcome:
        ids: dict[str, str | int] = {"run_id": str(args.run_id)}
        try:
            done = ctx.services.run_cancel().cancel(ctx.tenant_id, actor, args.run_id)
        except DefinitionError as exc:
            if exc.detail == ALREADY_ENDED_DETAIL:
                return Outcome("failed", ALREADY_ENDED, "the run had ended before it was cancelled", ids)
            raise
        if done["cancelled"]:
            return Outcome("succeeded", "run_cancelled", f"the run is now {done['status']}", ids)
        return Outcome("succeeded", ALREADY_ENDED, f"the run ended by itself: {done['status']}", ids)

    @staticmethod
    def _name(ctx: OperationContext, run: dict[str, Any]) -> str:
        """The agent or workflow the run belongs to (the proposer may read it, `inspect` checked), else what kind it is."""
        try:
            if run.get("workflow_id") and run.get("kind") == "workflow":
                found, _ = ctx.services.workflows().get(ctx.tenant_id, str(run["workflow_id"]))
            elif run.get("agent_id"):
                found, _ = ctx.services.agents().get(ctx.tenant_id, uuid.UUID(str(run["agent_id"])))
            else:
                return f"{run.get('kind') or 'a'} run"
            return bounded_name(str(found.get("name") or run.get("kind") or "run"))
        except ServiceError:
            return f"{run.get('kind') or 'a'} run"
