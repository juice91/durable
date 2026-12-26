"""What indexing a knowledge base's images would cost, before it is turned on (docs/knowledge/images.md).

    python -m eap_worker.kb_image_estimate --tenant <id> --knowledge-base <id> --mode pages [--sample 50] [--json]

Reads the knowledge base's PDF documents (EAP_DATABASE_URL) and extracts their images in the sandbox, exactly as an
ingest in that mode would, with the same limits and caps. It writes nothing: no blob, no row, no provider call. With
`--sample N`, N documents spread over the catalogue are read and the totals are scaled up from them. Embedding requests
are one per distinct image (an image shared by documents is embedded once), so a scaled figure is an upper estimate
where documents share images.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from collections import Counter
from typing import Any

from sqlalchemy import create_engine

from eap_blob_store.originals import OriginalError
from eap_knowledge import ExtractionFailed
from eap_run_store import KnowledgeStore
from eap_run_store.kb_originals import ForeignOriginalKey
from eap_schemas.knowledge import image_approx_tokens
from eap_worker import extract_sandbox
from eap_worker.config import WorkerSettings, extract_limits
from eap_worker.kb_ingest import image_caps
from eap_worker.kb_originals import load_content

PDF_MIME = "application/pdf"
_PAGE = 500


def _pdf_keys(store: KnowledgeStore, tenant: str, kb_id: str) -> list[str]:
    keys: list[str] = []
    after: str | None = None
    while page := store.list_documents(tenant, kb_id, limit=_PAGE, after=after):
        keys += [d["document_key"] for d in page if d["mime_type"].split(";")[0].strip().lower() == PDF_MIME]
        after = page[-1]["document_key"]
    return keys


def _spread(keys: list[str], sample: int | None) -> list[str]:
    if sample is None or sample >= len(keys):
        return keys
    return [keys[i * len(keys) // sample] for i in range(sample)]


async def estimate(
    store: KnowledgeStore, tenant: str, kb_id: str, mode: str, *, sample: int | None = None,
    progress: Any = None,
) -> dict[str, Any]:
    """The report of the module docstring. LookupError when the tenant has no such knowledge base."""
    if store.get_knowledge_base(tenant, kb_id) is None:
        raise LookupError("no such knowledge base in this tenant")
    keys = _pdf_keys(store, tenant, kb_id)
    chosen = _spread(keys, sample)
    max_images, max_bytes = image_caps()
    limits = extract_limits()
    measured: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    warnings: Counter[str] = Counter()
    distinct: dict[str, tuple[int, int]] = {}  # sha256 -> (bytes, approx tokens)

    async def one(key: str) -> None:
        document = await asyncio.to_thread(store.get_document, tenant, kb_id, key, include_content=True)
        if document is None:
            return
        try:
            await asyncio.to_thread(load_content, document)
        except (OriginalError, ForeignOriginalKey) as exc:
            failures[exc.code] += 1
            return
        try:
            result = await extract_sandbox.extract_images_in_sandbox(
                document["content"], mode=mode, max_images=max_images, max_total_bytes=max_bytes, limits=limits
            )
        except ExtractionFailed as exc:
            failures[exc.code] += 1
            return
        measured["documents"] += 1
        measured["documents_with_images"] += bool(result.images)
        measured["pages"] += result.pages
        warnings.update(result.warnings)
        for image in result.images:
            measured["images"] += 1
            measured["rendered_pages"] += image.source == "page"
            measured["image_bytes"] += len(image.data)
            distinct[hashlib.sha256(image.data).hexdigest()] = (
                len(image.data), image_approx_tokens(image.width, image.height)
            )

    step = limits.extract_concurrency  # as many documents in memory as children running
    for start in range(0, len(chosen), step):
        await asyncio.gather(*(one(key) for key in chosen[start : start + step]))
        if progress is not None:
            progress(min(start + step, len(chosen)), len(chosen))

    measured["embedding_requests"] = len(distinct)
    measured["stored_bytes"] = sum(size for size, _ in distinct.values())
    measured["approx_embedding_tokens"] = sum(tokens for _, tokens in distinct.values())
    names = (
        "documents_with_images", "pages", "images", "rendered_pages", "image_bytes", "embedding_requests",
        "stored_bytes", "approx_embedding_tokens",
    )
    read = measured["documents"]
    scale = (len(chosen) and len(keys) / len(chosen)) or 0.0
    return {
        "knowledge_base_id": kb_id,
        "mode": mode,
        "pdf_documents": len(keys),
        "documents_read": read,
        "documents_failed": dict(failures),
        "warnings": dict(warnings),
        "measured": {name: measured[name] for name in names},
        "estimated_total": {name: round(measured[name] * scale) for name in names},
        "sampled": len(chosen) < len(keys),
    }


def format_report(report: dict[str, Any]) -> str:
    lines = [
        f"knowledge base {report['knowledge_base_id']}, mode {report['mode']}: {report['pdf_documents']} PDF "
        f"documents, {report['documents_read']} read",
        f"{'':26}{'measured':>14}" + (f"{'estimated total':>18}" if report["sampled"] else ""),
    ]
    for name, value in report["measured"].items():
        total = f"{report['estimated_total'][name]:>18,}" if report["sampled"] else ""
        lines.append(f"{name:26}{value:>14,}{total}")
    for title in ("documents_failed", "warnings"):
        if report[title]:
            lines.append(f"{title}: " + ", ".join(f"{k} {v}" for k, v in sorted(report[title].items())))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eap_worker.kb_image_estimate",
        description="Estimate a knowledge base's images before turning them on. Writes nothing.",
    )
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--knowledge-base", required=True)
    parser.add_argument("--mode", required=True, choices=("embedded", "pages"))
    parser.add_argument("--sample", type=int, help="read only this many documents and scale up")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    if args.sample is not None and args.sample < 1:
        parser.error("--sample must be at least 1")

    def progress(done: int, total: int) -> None:
        print(f"\r{done}/{total} documents", end="", file=sys.stderr, flush=True)

    engine = create_engine(WorkerSettings.from_env().app_database_url)
    try:
        report = asyncio.run(estimate(
            KnowledgeStore(engine), args.tenant, args.knowledge_base, args.mode, sample=args.sample, progress=progress
        ))
    except LookupError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    print(file=sys.stderr)
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
