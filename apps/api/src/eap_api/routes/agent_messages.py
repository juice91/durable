"""Messages between a supervising run and its background children (docs/agents/communication.md): a run's history for
people, and the worker's permission check."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query

from eap_api.auth import Principal, current_principal
from eap_api.schemas import ErrorDetail
from eap_api.service_deps.agent_messages import AgentMessageAuthorizationServiceDep, RunMessageServiceDep

router = APIRouter(tags=["runs"])

PrincipalDep = Annotated[Principal, Depends(current_principal)]


@router.get("/runs/{run_id}/messages", responses={404: {"model": ErrorDetail}})
def list_run_messages(
    run_id: uuid.UUID,
    principal: PrincipalDep,
    service: RunMessageServiceDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 200,
) -> dict[str, Any]:
    """The messages the run sent or received (and those still waiting for it), oldest first: {items}. 404 unknown or
    another tenant's."""
    return service.history(principal.tenant_id, run_id, limit)


@router.get("/runs/{run_id}/children", responses={404: {"model": ErrorDetail}})
def list_background_children(
    run_id: uuid.UUID, principal: PrincipalDep, service: RunMessageServiceDep
) -> dict[str, Any]:
    """The children the run started in the background: {items}, oldest first, each with its status, the run that is
    active (for stopping it), its messages and the question it waits on. 404 unknown or another tenant's."""
    return service.children(principal.tenant_id, run_id)


# The worker's question before it wakes a run with a message. No identity chain: the credential is the worker's own
# short-lived token for one message (eap_run_store.run_tokens), checked by the service.
internal_router = APIRouter(
    prefix="/internal/agent-messages", tags=["internal"],
    responses={code: {"model": ErrorDetail} for code in (401, 404, 503)},
)


@internal_router.post("/authorization")
async def authorize_turn(
    service: AgentMessageAuthorizationServiceDep, authorization: Annotated[str | None, Header()] = None
) -> dict[str, Any]:
    """Internal, for the worker: may the message its token names still wake its recipient? Takes only that token."""
    scheme, _, credential = (authorization or "").partition(" ")
    return await service.authorize(credential.strip() if scheme.lower() == "bearer" else None)
