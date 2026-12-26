"""`kb.originals.move`: one bounded batch of the move of document originals to the blob store, as a workflow
step (docs/knowledge/originals.md). The moves are `kb_originals_move.move_batch`, the command's.

The result holds counts and the cursor `next_after` (a document id), nothing that names a key or content. A call
starts no document after TIME_BUDGET_SECONDS, and a write or read may take TRANSFER_TIMEOUT_SECONDS, so it ends
within 180 seconds. A call cut off midway is made again by the run's recovery: what moved is no longer in the
column. Who may name a knowledge base is checked when the workflow is published (`eap_run_store.definitions`).

- Arguments: `eap_schemas.tools.KbOriginalsMoveInput`.
- Errors, as `{error: {code, message}}`: `knowledge_base_not_found`, `source_not_found`, `blob_backend_not_set`,
  `original_unavailable` (the store does not answer). One document that fails only counts in `failed`.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from pydantic_ai import RunContext

from eap_run_store import KnowledgeStore
from eap_run_store.kb_sources import SourceStore
from eap_runtime import RunDeps, ToolRegistry
from eap_schemas.tools import KB_ORIGINALS_MOVE_TOOL_ID, TOOL_DECLARATIONS

from eap_worker.kb_originals_move import StoreNotAnswering, Transfers, blob_backend_is_set, move_batch

TIME_BUDGET_SECONDS = 120.0
TRANSFER_TIMEOUT_SECONDS = 30.0
STORE_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 1.0


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _move(tenant_id: str, knowledge_base_id: str, source_id: str | None, document_ids: list[str] | None,
          max_documents: int, after: str | None) -> dict[str, Any]:
    from eap_worker.runtime import get_runtime

    engine = get_runtime().engine
    store = KnowledgeStore(engine)
    if knowledge_base_id not in store.existing_knowledge_base_ids(tenant_id, [knowledge_base_id]):
        return _error("knowledge_base_not_found", "the knowledge base does not exist")
    if source_id is not None:
        source = SourceStore(engine).get(tenant_id, source_id)
        if source is None or str(source.knowledge_base_id) != knowledge_base_id:
            return _error("source_not_found", "the knowledge base has no such source")
    if not blob_backend_is_set():
        return _error("blob_backend_not_set", "no blob store is chosen for this platform (EAP_BLOB_BACKEND)")
    scope = {"source_id": source_id, "document_ids": document_ids}
    _, moved_before = store.original_counts(tenant_id, knowledge_base_id, **scope)
    transfers = Transfers(
        attempts=STORE_ATTEMPTS, backoff=RETRY_BACKOFF_SECONDS, timeout=TRANSFER_TIMEOUT_SECONDS,
        deadline=time.monotonic() + TIME_BUDGET_SECONDS)
    try:
        batch = move_batch(
            store, tenant_id, kb_id=knowledge_base_id, after=after, limit=max_documents, transfers=transfers,
            stop_if_store_is_down=True, **scope)
    except StoreNotAnswering as exc:
        return _error(exc.code, "object storage does not answer; nothing is lost, run the step again when it does")
    remaining, _ = store.original_counts(tenant_id, knowledge_base_id, **scope)
    totals = batch.totals
    return {
        "moved": totals["moved"], "already_moved": moved_before, "busy": totals["busy"], "changed": totals["changed"],
        "failed": totals["failed"], "remaining": remaining, "bytes_freed": totals["freed"],
        "bytes_stored": totals["stored"], "next_after": batch.next_after,
    }


async def kb_originals_move(
    ctx: RunContext[RunDeps],
    knowledge_base_id: str,
    source_id: str | None = None,
    document_ids: list[str] | None = None,
    max_documents: int = 100,
    after: str | None = None,
) -> dict[str, Any]:
    """Move one batch of originals (see the module docstring)."""
    return await asyncio.to_thread(
        _move, ctx.deps.tenant_id, knowledge_base_id, source_id, document_ids, max_documents, after)


def register_kb_originals_tool(registry: ToolRegistry) -> None:
    registry.register(TOOL_DECLARATIONS[KB_ORIGINALS_MOVE_TOOL_ID], kb_originals_move)


__all__ = ["kb_originals_move", "register_kb_originals_tool"]
