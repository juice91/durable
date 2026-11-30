"""Run subscription tools: the namespace `run.subscription.*` (docs/agents/run-subscriptions.md). Every body calls
the service the REST routes call, with the caller's access: a key's allowlists limit what it sees and changes."""

from __future__ import annotations

from typing import Any

from eap_api.deps import run_subscription_store_of, schedule_store_of
from eap_api.mcp_control.helpers import uid
from eap_api.mcp_control.routing import call_service
from eap_api.mcp_control.server import current_ctx
from eap_api.services.run_subscriptions import RunSubscriptionService
from eap_schemas.run_subscriptions import RunSubscriptionCreate, RunSubscriptionUpdate


def _service(ctx: Any) -> Any:
    return lambda db: RunSubscriptionService(
        db, run_subscription_store_of(ctx.app), ctx.stores[0], schedule_store_of(ctx.app)
    )


def register_tools(tool: Any) -> None:
    @tool("run.subscription.list")
    async def run_subscription_list(
        conversation_id: str | None = None, agent_id: str | None = None, workflow_id: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Run subscriptions (which conversation is woken when which workflow or schedule finishes), newest first."""
        ctx = current_ctx()
        filters = {
            name: None if value is None else str(uid(value, name))
            for name, value in (("conversation_id", conversation_id), ("agent_id", agent_id), ("workflow_id", workflow_id))
        }
        return await call_service(ctx, _service(ctx), lambda s: s.list(ctx.tenant_id, limit=limit, **filters))

    @tool("run.subscription.get")
    async def run_subscription_get(subscription_id: str) -> dict[str, Any]:
        """One run subscription, with why it was disabled if the platform disabled it."""
        ctx = current_ctx()
        sid = str(uid(subscription_id, "subscription_id"))
        return await call_service(ctx, _service(ctx), lambda s: s.get(ctx.tenant_id, sid))

    @tool("run.subscription.deliveries")
    async def run_subscription_deliveries(subscription_id: str, limit: int = 50) -> dict[str, Any]:
        """What a subscription did about each finished run: pending, started (turn_run_id) or skipped (reason)."""
        ctx = current_ctx()
        sid = str(uid(subscription_id, "subscription_id"))
        return await call_service(ctx, _service(ctx), lambda s: s.deliveries(ctx.tenant_id, sid, limit))

    @tool("run.subscription.create", manage=True)
    async def run_subscription_create(
        conversation_id: str, workflow_id: str | None = None, schedule_id: str | None = None,
        on: list[str] | None = None, enabled: bool = True,
    ) -> dict[str, Any]:
        """Wake the agent of `conversation_id` with one turn each time a run of the source finishes. Give exactly one
        of `workflow_id` (every run of it) and `schedule_id` (that schedule's runs). `on`: any of completed, failed,
        skipped, cancelled (default completed and failed)."""
        ctx = current_ctx()
        payload: dict[str, Any] = {
            "conversation_id": conversation_id, "enabled": enabled,
            "source": {"workflow_id": workflow_id, "schedule_id": schedule_id},
        }
        if on is not None:
            payload["on"] = on

        def create(service: RunSubscriptionService) -> dict[str, Any]:
            body = RunSubscriptionCreate.model_validate(payload)
            return service.create(
                ctx.tenant_id, conversation_id=str(body.conversation_id),
                workflow_id=None if body.source.workflow_id is None else str(body.source.workflow_id),
                schedule_id=None if body.source.schedule_id is None else str(body.source.schedule_id),
                on=list(body.on), enabled=body.enabled,
            )

        return await call_service(ctx, _service(ctx), create)

    @tool("run.subscription.update", manage=True)
    async def run_subscription_update(
        subscription_id: str, on: list[str] | None = None, enabled: bool | None = None
    ) -> dict[str, Any]:
        """Change which statuses wake the agent (`on`), or pause / resume it (`enabled`)."""
        ctx = current_ctx()
        sid = str(uid(subscription_id, "subscription_id"))

        def update(service: RunSubscriptionService) -> dict[str, Any]:
            body = RunSubscriptionUpdate.model_validate({"on": on, "enabled": enabled})
            return service.update(
                ctx.tenant_id, sid, on=None if body.on is None else list(body.on), enabled=body.enabled
            )

        return await call_service(ctx, _service(ctx), update)

    @tool("run.subscription.delete", manage=True)
    async def run_subscription_delete(subscription_id: str) -> dict[str, Any]:
        """Delete a run subscription. Turns it already started stay in the conversation."""
        ctx = current_ctx()
        sid = str(uid(subscription_id, "subscription_id"))
        await call_service(ctx, _service(ctx), lambda s: s.delete(ctx.tenant_id, sid))
        return {"deleted": True}
