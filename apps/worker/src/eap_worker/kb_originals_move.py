"""Move knowledge base originals from `kb_documents.content` to the blob store
(docs/knowledge/originals.md).

    python -m eap_worker.kb_originals_move [--tenant <id>] [--apply]

Without `--apply` it counts documents and the bytes their columns hold; nothing changes. With `--apply`, one
document at a time: write the blob, read it back and compare size and SHA-256, then, in one transaction that
checks the document did not change meanwhile, set the key and clear the column. A document that fails the
check keeps its column. A document an ingest run is working on is skipped. It can be stopped and run again.
It prints counts only.
The workflow step `kb.originals.move` (eap_worker.kb_originals_tool) makes the same moves with `move_batch`.

Run it after the release is deployed and no API or worker of an earlier release remains: those cannot read a
moved document. Reads EAP_DATABASE_URL and EAP_BLOB_*. Exit status: 0 done, 1 a document failed its check,
2 no blob backend is chosen.
"""

from __future__ import annotations

import argparse
import binascii
import hashlib
import logging
import os
import sys
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import create_engine

from eap_blob_store.originals import (
    OriginalError,
    OriginalUnavailable,
    content_bytes,
    content_text,
    read_original,
)
from eap_run_store import KnowledgeStore
from eap_run_store.kb_originals import Original

from eap_worker.attachments import blob_store
from eap_worker.config import WorkerSettings
from eap_worker.kb_originals import is_binary, save_original

log = logging.getLogger("eap_worker.kb_originals_move")


# A store that fails this many documents one after another, each after its retries, is not answering.
STORE_FAILURES_IN_A_ROW = 2


class StoreNotAnswering(OriginalUnavailable):
    """The store fails whatever is asked of it: walking on would only fail every other document too."""


def blob_backend_is_set() -> bool:
    """An unset backend would mean a local directory, and a move clears the column."""
    return bool(os.environ.get("EAP_BLOB_BACKEND", "").strip())


@dataclass(frozen=True)
class Transfers:
    """How one call asks the store: the attempts for a transient error, the pause before the second (doubled
    after each), and the time one write or read may take. `deadline` (time.monotonic): no attempt after it."""

    attempts: int = 1
    backoff: float = 0.0
    timeout: float | None = None
    deadline: float | None = None

    def passed(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline


@dataclass(frozen=True)
class Batch:
    totals: Counter[str]
    # The id to go on after; None when the walk passed every document of the scope.
    next_after: str | None


def _copy(store: KnowledgeStore, row: dict[str, Any], transfers: Transfers) -> Original:
    """Write one original and read it back, comparing size and SHA-256."""
    content, binary = row["content"], is_binary(row["mime_type"])
    data = content_bytes(content, binary=binary)
    if content_text(data, binary=binary) != content:  # the column could not be rebuilt from the bytes
        raise ValueError("not canonical")
    original = save_original(
        row["tenant_id"], row["kb_id"], content, binary, engine=store.engine, timeout=transfers.timeout)
    limit = {} if transfers.timeout is None else {"timeout": transfers.timeout}
    read_original(blob_store(), original.key, original.size, original.sha256, **limit)
    return original


def _move_one(
    store: KnowledgeStore, row: dict[str, Any], totals: Counter[str], transfers: Transfers = Transfers()
) -> bool:
    """Move one document and count what happened. True when the store did not answer: it raised or timed out
    on every attempt (other bytes read back, or a blob reported missing, is an answer)."""
    content = row["content"]
    for attempt in range(1, transfers.attempts + 1):
        try:
            original = _copy(store, row, transfers)
            break
        except (OriginalError, ValueError, binascii.Error) as exc:
            unanswered = isinstance(exc, OriginalUnavailable) and exc.__cause__ is not None
            if unanswered and attempt < transfers.attempts and not transfers.passed():
                time.sleep(transfers.backoff * 2 ** (attempt - 1))
                continue
            totals["failed"] += 1
            log.warning("document %s of tenant %s keeps its column (%s)", row["id"], row["tenant_id"], type(exc).__name__)
            return unanswered
    moved = store.move_original(
        row["tenant_id"], row["id"], original=original, latest_version=row["latest_version"],
        mime_type=row["mime_type"], content_hash=row["content_hash"],
        content_md5=hashlib.md5(content.encode("utf-8"), usedforsecurity=False).hexdigest(),
    )
    if moved:
        totals["moved"] += 1
        totals["freed"] += len(content.encode("utf-8"))
        totals["stored"] += original.size
    else:
        totals["changed"] += 1
    return False


def move_batch(
    store: KnowledgeStore, tenant_id: str | None, *, kb_id: str | None = None, source_id: str | None = None,
    document_ids: Sequence[str] | None = None, after: str | None = None, limit: int | None = None,
    transfers: Transfers = Transfers(), stop_if_store_is_down: bool = False,
) -> Batch:
    """Move the documents of the scope after `after`, in id order: at most `limit`, and none started after
    `transfers.deadline` (at least one is, so a caller always gets further). A document an ingest run is working
    on is counted `busy` and passed. `stop_if_store_is_down`: raise StoreNotAnswering instead of walking on."""
    totals: Counter[str] = Counter()
    walked = in_a_row = unanswered = 0
    last = after
    while row := store.next_inline_original(
        tenant_id, after=last, kb_id=kb_id, source_id=source_id, document_ids=document_ids
    ):
        if walked and ((limit is not None and walked >= limit) or transfers.passed()):
            break
        walked += 1
        last = row["id"]
        if row["busy"]:
            totals["busy"] += 1
            continue
        if _move_one(store, row, totals, transfers):
            unanswered += 1
            in_a_row += 1
            if stop_if_store_is_down and in_a_row >= STORE_FAILURES_IN_A_ROW:
                raise StoreNotAnswering()
        else:
            in_a_row = 0
    if stop_if_store_is_down and unanswered and not totals["moved"] + totals["changed"]:
        raise StoreNotAnswering()
    return Batch(totals, last if row else None)


def main(argv: list[str] | None = None, *, engine: Any = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eap_worker.kb_originals_move",
        description="Move knowledge base originals from Postgres to the blob store.",
    )
    parser.add_argument("--tenant", help="one tenant only")
    parser.add_argument("--apply", action="store_true", help="move them (without it: counts only)")
    args = parser.parse_args(argv)
    if args.apply and not blob_backend_is_set():
        print("set EAP_BLOB_BACKEND (and its variables) before --apply", file=sys.stderr)
        return 2
    engine = engine or create_engine(WorkerSettings.from_env().app_database_url)
    store = KnowledgeStore(engine)
    documents, size = store.inline_originals(args.tenant)
    print(f"documents: {documents}")
    print(f"bytes to free: {size}")
    if not args.apply:
        print("nothing was changed (add --apply)")
        return 0
    totals = move_batch(store, args.tenant).totals
    print(f"moved: {totals['moved']}")
    print(f"bytes freed: {totals['freed']}")
    print(f"bytes stored: {totals['stored']}")
    print(f"skipped, an ingest is working: {totals['busy']}")
    print(f"changed meanwhile: {totals['changed']}")
    print(f"failed the check: {totals['failed']}")
    return 1 if totals["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
