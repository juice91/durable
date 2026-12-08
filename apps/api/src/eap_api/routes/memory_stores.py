"""Shared memory stores (docs/memory/shared-memory.md). Records are written by agents only: this API reads and forgets.

- POST   /memory-stores                         201 the store (ETag); 409 `memory_store_name_conflict`;
                                                422 `embedding_model_not_allowed`
- GET    /memory-stores                         {items}: the stores the caller may read (`include_archived`)
- GET    /memory-stores/{id}                    the store (ETag); 404
- PATCH  /memory-stores/{id}                    name and/or description, with If-Match
- POST   /memory-stores/{id}/archive            the archived store (idempotent)
- GET    /memory-stores/{id}/records            {items, next_cursor}, newest first, active ones unless
                                                `include_inactive`; `subject` filters
- GET    /memory-stores/{id}/records/{record}   one record, active or not
- DELETE /memory-stores/{id}/records/{record}   forget it (a tombstone stays); 204, idempotent
- POST   /memory-stores/{id}/recall             search the store (a recorded `memory.search` tool run the worker
                                                executes; see eap_api.services.shared_memory_recall)"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse
from eap_schemas.memory import DEFAULT_SHARED_RECALL_K, MAX_SHARED_RECALL_K
from eap_schemas.run_ids import ClientRunId
from eap_schemas.tools import MAX_SEARCH_QUERY_CHARS
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from eap_api.auth import Principal, current_principal
from eap_api.concurrency import IfMatch, etag_responses, read_response, stamp
from eap_api.schemas import ErrorDetail
from eap_api.service_deps.knowledge import SharedMemoryRecallServiceDep, SharedMemoryServiceDep

router = APIRouter(
    tags=["memory stores"],
    responses={401: {"model": ErrorDetail}, 403: {"model": ErrorDetail}, 404: {"model": ErrorDetail}, 503: {"model": ErrorDetail}},
)
PrincipalDep = Annotated[Principal, Depends(current_principal)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Description = Annotated[str, StringConstraints(max_length=2000)]
RECALL_WAIT_SECONDS = 15.0


class MemoryStoreCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    description: Description | None = None
    # Every record of the store is embedded with it; it cannot change.
    embedding_model: str = Field(min_length=1, max_length=200)


class MemoryRecallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=MAX_SEARCH_QUERY_CHARS)
    k: int = Field(default=DEFAULT_SHARED_RECALL_K, ge=1, le=MAX_SHARED_RECALL_K)
    subject: str | None = Field(default=None, min_length=1, max_length=128)
    run_id: ClientRunId | None = None  # send it again to follow, or retry, the same recall


class MemoryStorePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    description: Description | None = None  # null clears it; leave it out to keep it


@router.post("/memory-stores", status_code=status.HTTP_201_CREATED, responses={409: {"model": ErrorDetail}})
def create_memory_store(body: MemoryStoreCreate, principal: PrincipalDep, service: SharedMemoryServiceDep) -> JSONResponse:
    made = service.create(
        principal.tenant_id, name=body.name, description=body.description, embedding_model=body.embedding_model
    )
    return stamp(JSONResponse(status_code=status.HTTP_201_CREATED, content=made), made["revision"])  # type: ignore[return-value]


@router.get("/memory-stores")
def list_memory_stores(principal: PrincipalDep, service: SharedMemoryServiceDep, include_archived: bool = False) -> dict:
    return service.list(principal.tenant_id, include_archived=include_archived)


@router.get("/memory-stores/{store_id}", responses={**etag_responses(write=False)})
def get_memory_store(store_id: str, principal: PrincipalDep, service: SharedMemoryServiceDep) -> JSONResponse:
    found = service.get(principal.tenant_id, store_id)
    return read_response(found, found["revision"])


@router.patch("/memory-stores/{store_id}", responses={**etag_responses(), 409: {"model": ErrorDetail}})
def update_memory_store(
    store_id: str, body: MemoryStorePatch, principal: PrincipalDep, service: SharedMemoryServiceDep, pre: IfMatch
) -> JSONResponse:
    """Change a store. Send the ETag you read as `If-Match`: a stale one is 412 `revision_mismatch` with the current
    store (see eap_api.concurrency)."""
    changes = {k: getattr(body, k) for k in body.model_fields_set}
    changed = service.update(principal.tenant_id, store_id, expected_revision=pre.expected, **changes)
    return pre.respond(changed, changed["revision"])


@router.post("/memory-stores/{store_id}/archive")
def archive_memory_store(store_id: str, principal: PrincipalDep, service: SharedMemoryServiceDep) -> JSONResponse:
    archived = service.archive(principal.tenant_id, store_id)
    return read_response(archived, archived["revision"])


@router.get("/memory-stores/{store_id}/records")
def list_memory_records(
    store_id: str, principal: PrincipalDep, service: SharedMemoryServiceDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50, cursor: Annotated[str | None, Query(max_length=256)] = None,
    include_inactive: bool = False, subject: Annotated[str | None, Query(max_length=128)] = None,
) -> dict:
    return service.list_records(
        principal.tenant_id, store_id, limit=limit, cursor=cursor, include_inactive=include_inactive, subject=subject
    )


@router.get("/memory-stores/{store_id}/records/{record_id}")
def get_memory_record(store_id: str, record_id: str, principal: PrincipalDep, service: SharedMemoryServiceDep) -> dict:
    return service.get_record(principal.tenant_id, store_id, record_id)


@router.delete(
    "/memory-stores/{store_id}/records/{record_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
def forget_memory_record(
    store_id: str, record_id: str, principal: PrincipalDep, service: SharedMemoryServiceDep
) -> Response:
    service.forget_record(principal.tenant_id, store_id, record_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/memory-stores/{store_id}/recall",
    responses={202: {"description": "still running"}, 409: {"model": ErrorDetail}, 422: {"model": ErrorDetail}},
)
async def recall_memory_records(
    store_id: str, body: MemoryRecallRequest, request: Request, principal: PrincipalDep,
    service: SharedMemoryRecallServiceDep,
    wait: Annotated[float, Query(ge=0.0, le=RECALL_WAIT_SECONDS)] = RECALL_WAIT_SECONDS,
) -> JSONResponse:
    """Search a store as an agent's `recall_shared_memory` does. Needs `read` on the store. 200 `{run_id, store_id,
    status: completed, notice, hits: [{record_id, store_id, store_name, subject, content, writer_kind, writer_id,
    created_at, trust, score, matched}]}` (`run_id` null: the store holds nothing that could match); 200 with `status`
    failed and `error` when the run failed; 202 `{run_id, store_id, status}` after `wait` seconds (default and maximum
    15) while it still runs. 404 a store the caller may not read; 409 `memory_store_archived` or `run_id_conflict`;
    422 invalid input; 503 `enqueue_failed` (retry with the same run_id)."""
    finished, view = await service.recall(
        principal.tenant_id, store_id, query=body.query, k=body.k, subject=body.subject, run_id=body.run_id,
        wait_seconds=wait, gone=request.is_disconnected,
    )
    return JSONResponse(status_code=status.HTTP_200_OK if finished else status.HTTP_202_ACCEPTED, content=view)
