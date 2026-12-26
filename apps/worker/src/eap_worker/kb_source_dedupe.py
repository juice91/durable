"""Store each datasheet of a product catalogue source once (docs/kb-sources.md, "One document per datasheet").

    python -m eap_worker.kb_source_dedupe --tenant <id> --source <id> [--apply]

For every datasheet URL the source holds a document for, one ready document stays (the newest), takes the
key of a shared datasheet without being extracted or embedded again, and every part's ledger row points at
it; the other copies are deleted with their chunks. Without `--apply` nothing changes. It prints counts only.

One transaction per URL, so it can be stopped and run again. It does not start, and stops, while a sync of
the source runs. A URL with a document an ingest run is working on, or with no ready document, is left alone.
Reads EAP_DATABASE_URL. Exit status: 0 done, 1 no such catalogue source, 2 a sync is running.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from typing import Any

from sqlalchemy import create_engine

from eap_kb_sources.adapter import SINGLE_DOCUMENT_TYPES, shared_document_key
from eap_run_store.kb_shared_documents import SharedDocumentStore
from eap_run_store.kb_sources import SourceStore
from eap_worker.config import WorkerSettings

CATALOGUE_KIND = "product_catalog"  # a repository source names its documents by path: left alone


def _report(totals: Counter[str], apply: bool) -> str:
    lines = [
        f"urls: {totals['urls']}",
        f"documents: {totals['documents']}",
        f"{'deleted' if apply else 'to delete'}: {totals['deleted']}",
        f"parts {'repointed' if apply else 'to repoint'}: {totals['linked']}",
        f"urls skipped, an ingest is running: {totals['in_flight']}",
        f"urls skipped, no ready document: {totals['none_ready']}",
    ]
    if not apply:
        lines.append("nothing was changed (add --apply)")
    return "\n".join(lines)


def main(argv: list[str] | None = None, *, engine: Any = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eap_worker.kb_source_dedupe",
        description="Keep one knowledge-base document per datasheet URL of a catalogue source.",
    )
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--apply", action="store_true", help="change the data (without it: counts only)")
    args = parser.parse_args(argv)
    engine = engine or create_engine(WorkerSettings.from_env().app_database_url)
    source = SourceStore(engine).get(args.tenant, args.source)
    if source is None or source.kind != CATALOGUE_KIND:
        print("no such product catalogue source in this tenant", file=sys.stderr)
        return 1
    store = SharedDocumentStore(engine)
    kb_id = source.knowledge_base_id
    totals: Counter[str] = Counter()
    status = 0
    for relationship, url in store.document_urls(args.tenant, kb_id, source.id, sorted(SINGLE_DOCUMENT_TYPES)):
        if store.sync_running(args.tenant, source.id):
            print("a sync of this source is running: run again when it has ended", file=sys.stderr)
            status = 2
            break
        merge = store.consolidate(
            args.tenant, kb_id, source.id, relationship, url,
            shared_document_key(source.id, relationship, url), apply=args.apply,
        )
        totals["urls"] += 1
        totals["documents"] += merge.copies
        totals["deleted"] += merge.deleted
        totals["linked"] += merge.linked
        if merge.skipped:
            totals[merge.skipped] += 1
    print(_report(totals, args.apply))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
