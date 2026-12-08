"""Shared memory stores: the business logic behind `eap_api.routes.memory_stores` (docs/memory/shared-memory.md).

A store is the resource: `create` on the collection, `read` to see it and its records, `edit` to rename it or to forget a
record, `archive` to retire it. Records are read and forgotten here and written by agents only (the worker's tools):
there is no way to write a record's content through the API. Which agent may read or write a store is an agent grant
(`eap_api.services.agent_grants`)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from eap_run_store import (
    RevisionMismatch,
    SharedMemoryRecordNotFound,
    SharedMemoryStore,
    SharedMemoryStoreNameConflict,
    SharedMemoryStoreNotFound,
)
from eap_run_store.cursor import InvalidRunCursor
from eap_run_store.knowledge import HNSW_DIMENSIONS
from eap_schemas.embedding_policy import EmbeddingModel, EmbeddingModelNotAllowed, EmbeddingModelPolicy

from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.services.errors import Conflict, InvalidInput, NotFound, Unavailable
from eap_api.services.revision_conflict import stale_revision

KIND = "memory_store"
STORE_NOT_FOUND = "Memory store not found"
RECORD_NOT_FOUND = "Memory record not found"
UNSET: Any = object()


def _view(row: Mapping[str, Any]) -> dict[str, Any]:
    """A store or record row as the API answers it (no tenant id; times as ISO 8601)."""
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in row.items() if k != "tenant_id"}


def _model(model_id: str) -> EmbeddingModel:
    try:
        model = EmbeddingModelPolicy.from_env().resolve(model_id)
    except EmbeddingModelNotAllowed as exc:
        raise InvalidInput(str(exc), code="embedding_model_not_allowed") from None
    except ValueError:  # checked at startup; the environment changed under the process
        raise Unavailable("the embedding model allowlist is misconfigured", code="embedding_policy_invalid") from None
    if model.dimensions not in HNSW_DIMENSIONS:
        raise InvalidInput(
            f"embedding model '{model_id}' has {model.dimensions} dimensions; a memory store needs one of "
            f"{', '.join(map(str, HNSW_DIMENSIONS))}", code="embedding_model_not_allowed",
        )
    return model


def _name_conflict() -> Conflict:
    return Conflict("a memory store with this name exists", code="memory_store_name_conflict")


class SharedMemoryService(AccessBound):
    def __init__(self, store: SharedMemoryStore, access: Access | None = None) -> None:
        self.store = store
        self._access = access  # None: no caller to check (see eap_api.services.access)

    def _require(self, action: str, store_id: str) -> None:
        acl.require(self._access, action, KIND, str(store_id))

    def _found(self, tenant_id: str, store_id: str) -> dict[str, Any]:
        try:
            return self.store.get(tenant_id, store_id)
        except SharedMemoryStoreNotFound:
            raise NotFound(STORE_NOT_FOUND) from None

    # -- the resource ---------------------------------------------------------------------------------------------

    def create(self, tenant_id: str, *, name: str, embedding_model: str, description: str | None) -> dict[str, Any]:
        acl.require(self._access, "create", KIND, None)
        model = _model(embedding_model)
        creator = None if self._access is None else self._access.principal.subject
        try:
            made = self.store.create(
                tenant_id, name=name, description=description, embedding_model=model.id, dimensions=model.dimensions,
                created_by=creator,
            )
        except SharedMemoryStoreNameConflict:
            raise _name_conflict() from None
        acl.register(self._access, KIND, made["id"])
        return _view(made)

    def list(self, tenant_id: str, *, include_archived: bool = False) -> dict[str, Any]:
        stores = self.store.list(tenant_id, include_archived=include_archived)
        allowed = set(acl.keep(acl.visible(self._access, KIND), [s["id"] for s in stores]))
        return {"items": [_view(s) for s in stores if s["id"] in allowed]}

    def get(self, tenant_id: str, store_id: str) -> dict[str, Any]:
        self._require("read", store_id)
        return _view(self._found(tenant_id, store_id))

    def update(
        self, tenant_id: str, store_id: str, *, name: str | None = None, description: Any = UNSET,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Rename and/or set the description. A stale `expected_revision` is a Conflict (412) carrying the current one."""
        self._require("edit", store_id)
        changes: dict[str, Any] = {"name": name}
        if description is not UNSET:
            changes["description"] = description
        try:
            return _view(self.store.update(tenant_id, store_id, expected_revision=expected_revision, **changes))
        except SharedMemoryStoreNotFound:
            raise NotFound(STORE_NOT_FOUND) from None
        except SharedMemoryStoreNameConflict:
            raise _name_conflict() from None
        except RevisionMismatch:
            current = _view(self._found(tenant_id, store_id))
            raise stale_revision(expected_revision, current, current["revision"]) from None

    def archive(self, tenant_id: str, store_id: str) -> dict[str, Any]:
        """Retire the store: no run reads or writes it any more. Its records and grants stay."""
        self._require("archive", store_id)
        try:
            return _view(self.store.archive(tenant_id, store_id))
        except SharedMemoryStoreNotFound:
            raise NotFound(STORE_NOT_FOUND) from None

    # -- records --------------------------------------------------------------------------------------------------

    def list_records(
        self, tenant_id: str, store_id: str, *, limit: int, cursor: str | None, include_inactive: bool,
        subject: str | None,
    ) -> dict[str, Any]:
        self._require("read", store_id)
        try:
            items, next_cursor = self.store.list_records(
                tenant_id, store_id, limit=limit, cursor=cursor, include_inactive=include_inactive, subject=subject
            )
        except SharedMemoryStoreNotFound:
            raise NotFound(STORE_NOT_FOUND) from None
        except InvalidRunCursor:
            raise InvalidInput("cursor is not valid", code="invalid_cursor") from None
        except ValueError as exc:  # the subject: the store's fixed message, never the value
            raise InvalidInput(str(exc).replace("resource_id", "subject"), code="invalid_subject") from None
        return {"items": [_view(r) for r in items], "next_cursor": next_cursor}

    def get_record(self, tenant_id: str, store_id: str, record_id: str) -> dict[str, Any]:
        self._require("read", store_id)
        try:
            return _view(self.store.get_record(tenant_id, store_id, record_id))
        except SharedMemoryRecordNotFound:
            raise NotFound(RECORD_NOT_FOUND) from None

    def forget_record(self, tenant_id: str, store_id: str, record_id: str) -> None:
        """Leave a tombstone: the record is no longer recalled. Idempotent."""
        self._require("edit", store_id)
        try:
            self.store.forget_record(tenant_id, store_id, record_id)
        except (SharedMemoryStoreNotFound, SharedMemoryRecordNotFound):
            raise NotFound(RECORD_NOT_FOUND) from None
