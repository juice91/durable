"""`architect.set_up`: create the built-in agents the Architect works with (design: "Studio operations as cards", section 3).

A tenant that has never opened the Architect page has none of them. The card says which agents it creates and which model
they use; approving creates them as the approver. With no model available there is nothing to create yet: a person picks
one on the Architect page (`needs_studio`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict

from eap_api.services.errors import Conflict
from eap_api.services.operations.card import bounded_name
from eap_api.services.operations.registry import Facts, NeedsStudio, Outcome, OperationContext
from eap_schemas import settings as platform_settings
from eap_schemas.operations import CardTarget

ALREADY_SET_UP = "already_set_up"


class ArchitectSetUpArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _page() -> str:
    """The Architect page in Studio (`EAP_STUDIO_URL` makes it absolute)."""
    base = (platform_settings.get("EAP_STUDIO_URL") or "").rstrip("/")
    return f"{base}/architect"


class ArchitectSetUp:
    id = "architect.set_up"
    tier = 1
    summary = "Create the built-in agents the Architect uses (the Architect and its two drafters)."
    args = ArchitectSetUpArgs
    inputs: tuple = ()
    self_only = False

    def describe(self, ctx: OperationContext, args: ArchitectSetUpArgs) -> Facts:
        seeded, model = ctx.services.architect().seed_status(ctx.tenant_id)
        if seeded:
            raise Conflict("the Architect is set up already", code=ALREADY_SET_UP)
        if model is None:
            raise NeedsStudio(_page(), "No model is available for the Architect yet, so a person picks one on its page in Studio.")
        return Facts(
            title="Set up the Architect",
            target=CardTarget(kind="architect", id=ctx.tenant_id, name="Architect", studio_url=_page()),
            effects=(
                "creates the built-in agents the Architect uses (the Architect, the agent drafter and the workflow drafter)",
                f"uses model {bounded_name(model)}",
            ),
            undo="the agents can be archived in Studio",
            needs=("create agent",),
        )

    def subject(self, ctx: OperationContext, args: ArchitectSetUpArgs) -> dict[str, Any]:
        seeded, model = ctx.services.architect().seed_status(ctx.tenant_id)
        return {"seeded": seeded, "model": model}

    def authorize(self, ctx: OperationContext, args: ArchitectSetUpArgs) -> None:
        ctx.access.require("create", "agent", None)

    def execute(self, ctx: OperationContext, actor: str, args: ArchitectSetUpArgs, inputs: Mapping[str, Any]) -> Outcome:
        seeded, _ = ctx.services.architect().ensure_seed(ctx.tenant_id, actor)
        return Outcome("succeeded", None, "the Architect is set up", {"architect_agent_id": str(seeded["architect_agent_id"])})
