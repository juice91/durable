"""Put one document's original in the blob store the only way there is: the move's per-document step."""

from __future__ import annotations

from collections import Counter

from eap_run_store import KnowledgeStore
from eap_worker.kb_originals_move import _move_one


def move_document(store: KnowledgeStore, tenant_id: str, document_id: str) -> None:
    after: str | None = None
    while row := store.next_inline_original(tenant_id, after=after, orphan_after_seconds=0):
        after = row["id"]
        if row["id"] == str(document_id):
            totals: Counter[str] = Counter()
            _move_one(store, row, totals)
            assert totals["moved"] == 1, totals
            return
    raise AssertionError("no such document with its original in the database")
