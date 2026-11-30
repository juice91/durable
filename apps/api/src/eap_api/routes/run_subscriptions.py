"""Run subscriptions (docs/agents/run-subscriptions.md): a finished run wakes the agent of a conversation."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Response, status

from eap_api.auth import Principal, current_principal
from eap_api.request_guard import GuardedJsonRoute
from eap_api.schemas import ErrorDetail
from eap_api.service_deps.run_subscriptions import (
    RunSubscriptionAuthorizationServiceDep,
    RunSubscriptionServiceDep,
)
from eap_schemas.run_subscriptions import RunSubscriptionCreate, RunSubscriptionUpdate

router = APIRouter(
    prefix="/run-subscriptions", tags=["run subscriptions"], route_class=GuardedJsonRoute,
    responses={code: {"model": ErrorDetail} for code in (403, 404, 409, 422)},
)
PrincipalDep = Annotated[Principal, Depends(current_principal)]
LimitQ = Annotated[int, Query(ge=1, le=200)]


def _id(value: uuid.UUID | None) -> str | None:
    return None if value is None else str(value)


@router.get("")
def list_subscriptions(
    principal: PrincipalDep, service: RunSubscriptionServiceDep, conversation_id: uuid.UUID | None = None,
    agent_id: uuid.UUID | None = None, workflow_id: uuid.UUID | None = None, limit: LimitQ = 100,
) -> dict[str, Any]:
    """The tenant's subscriptions the caller may read, newest first, narrowed by conversation, agent or workflow."""
    return service.list(
        principal.tenant_id, conversation_id=_id(conversation_id), agent_id=_id(agent_id),
        workflow_id=_id(workflow_id), limit=limit,
    )


@router.post("", status_code=status.HTTP_201_CREATED)
def create_subscription(
    body: RunSubscriptionCreate, principal: PrincipalDep, service: RunSubscriptionServiceDep
) -> dict[str, Any]:
    return service.create(
        principal.tenant_id, conversation_id=str(body.conversation_id), workflow_id=_id(body.source.workflow_id),
        schedule_id=_id(body.source.schedule_id), on=list(body.on), enabled=body.enabled,
    )


@router.get("/{subscription_id}")
def get_subscription(
    subscription_id: uuid.UUID, principal: PrincipalDep, service: RunSubscriptionServiceDep
) -> dict[str, Any]:
    return service.get(principal.tenant_id, str(subscription_id))


@router.patch("/{subscription_id}")
def update_subscription(
    subscription_id: uuid.UUID, body: RunSubscriptionUpdate, principal: PrincipalDep,
    service: RunSubscriptionServiceDep,
) -> dict[str, Any]:
    """Change `on` or `enabled`. Only runs that finish after the change are delivered; enabling it records the
    caller as the one it delivers for."""
    return service.update(
        principal.tenant_id, str(subscription_id), on=None if body.on is None else list(body.on), enabled=body.enabled
    )


@router.delete("/{subscription_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_subscription(
    subscription_id: uuid.UUID, principal: PrincipalDep, service: RunSubscriptionServiceDep
) -> Response:
    service.delete(principal.tenant_id, str(subscription_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{subscription_id}/deliveries")
def list_deliveries(
    subscription_id: uuid.UUID, principal: PrincipalDep, service: RunSubscriptionServiceDep, limit: LimitQ = 100
) -> dict[str, Any]:
    """What the subscription did about each finished run: pending, started (the turn run) or skipped with a reason."""
    return service.deliveries(principal.tenant_id, str(subscription_id), limit)


# The worker's question before each delivery. No identity chain: the credential is the worker's own short-lived token
# for one subscription (eap_run_store.run_tokens), checked by the service; a person's or a key's bearer is a 401.
internal_router = APIRouter(
    prefix="/internal/run-subscriptions", tags=["internal"],
    responses={code: {"model": ErrorDetail} for code in (401, 404, 503)},
)


@internal_router.post("/authorization")
async def authorize_delivery(
    service: RunSubscriptionAuthorizationServiceDep, authorization: Annotated[str | None, Header()] = None
) -> dict[str, Any]:
    """Internal, for the worker: may the subscription its token names still deliver? Takes only that token."""
    scheme, _, credential = (authorization or "").partition(" ")
    return await service.authorize(credential.strip() if scheme.lower() == "bearer" else None)
