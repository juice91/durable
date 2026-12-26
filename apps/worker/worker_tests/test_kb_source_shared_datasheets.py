"""One datasheet stored once for every part number that shares it: the real facade and the real datasheet
step of the product catalogue adapter over Postgres, and the operator's `eap_worker.kb_source_dedupe`.

Documents are stored and their ingest hand-off recorded; nothing embeds. A "walk" is one facade: what it
confirmed it does not ask the provider about again."""

from __future__ import annotations

import asyncio
import base64
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import text

from eap_blob_store import FsBlobStore
from eap_kb_sources.adapter import DocumentPolicy, SegmentCounters, shared_document_key
from eap_kb_sources_acme.documents import sync_datasheet
from eap_run_store import knowledge
from eap_run_store.platform_reads import get_knowledge_base
from eap_worker import attachments
from eap_worker import kb_source_dedupe as dedupe
from eap_worker import kb_source_sync as sync
from eap_worker.kb_originals import load_content
from worker_tests.kb_original_helpers import move_document
from worker_tests.test_kb_source_sync import env, fake, launched, scalar  # noqa: F401 - fixtures

URL = "https://docs.example.com/lit/lm2596.pdf"
OTHER = "https://docs.example.com/lit/lm2596-rev.pdf"


def sheets_bytes(url: str, revision: str) -> bytes:
    return f"%PDF-1.4\n{url} {revision}\n%%EOF".encode()


class Sheets:
    """The provider's document server, as the adapter's HTTP client."""

    def __init__(self) -> None:
        self.files: dict[str, tuple[bytes, str]] = {}
        self.requests: list[str] = []
        self.downloads = 0
        self.put(URL, "r1")
        self.put(OTHER, "other")

    def put(self, url: str, revision: str) -> None:
        self.files[url] = (sheets_bytes(url, revision), f'"{revision}"')

    async def request(self, method, url, *, headers, max_bytes, auth_failures):
        self.requests.append(url)
        body, etag = self.files[url]
        if headers.get("If-None-Match") == etag:
            return SimpleNamespace(status=304, body=b"", headers={})
        self.downloads += 1
        return SimpleNamespace(status=200, body=body, headers={"etag": etag})

    def require_pdf(self, fetched) -> None:
        pass


class Walk:
    def __init__(self, env, sheets) -> None:
        self.env, self.sheets = env, sheets
        self.facade = sync.WorkerStoreFacade(env.tenant, env.source.id, env.kb_id, str(uuid.uuid4()), DocumentPolicy())
        self.counters = SegmentCounters()

    def part(self, name: str, url: str = URL):
        entity = self.facade.upsert_entity(name)
        product = {"DatasheetUrl": url, "GenericProductIdentifier": name.split("-")[0]}
        asyncio.run(sync_datasheet(
            self.sheets, self.facade, entity, product, DocumentPolicy(), self.counters, self.env.source.id
        ))
        return entity


class OldWalk(Walk):
    """The adapter as it was: a document per part, under the key derived from the part."""

    def part(self, name: str, url: str = URL):
        entity = self.facade.upsert_entity(name)
        body, etag = self.sheets.files[url]
        self.facade.submit_document(
            entity, "datasheet", url, body, mime_type="application/pdf", title=f"{name} datasheet", etag=etag
        )
        return entity


@pytest.fixture
def sheets():
    return Sheets()


def docs(env) -> list[dict[str, Any]]:
    return env.kb.list_documents(env.tenant, env.kb_id)


def key_of(env, url: str = URL) -> str:
    return shared_document_key(env.source.id, "datasheet", url)


def ready(env) -> None:
    """As a finished ingest leaves the documents."""
    with env.engine.begin() as conn:
        conn.execute(
            text("UPDATE kb_documents SET status = 'ready', active_version = latest_version WHERE tenant_id = :t"),
            {"t": env.tenant},
        )


def rows(env) -> dict[str, list[tuple[str, str, str | None]]]:
    """part -> [(document key, status, error)] of its live ledger rows."""
    with env.engine.connect() as conn:
        found = conn.execute(
            text(
                "SELECT e.canonical_name, l.document_key, l.status, l.error_code FROM kb_entity_documents l"
                " JOIN kb_entities e ON e.tenant_id = l.tenant_id AND e.id = l.entity_id"
                " WHERE l.tenant_id = :t AND l.status <> 'removed' ORDER BY 1, 2"
            ),
            {"t": env.tenant},
        ).all()
    out: dict[str, list] = {}
    for name, key, status, error in found:
        out.setdefault(name, []).append((key, status, error))
    return out


# --------------------------------------------------------------------------------------- the sync


def test_parts_that_share_a_url_make_one_document_one_download_and_one_ingest_run(env, launched, sheets):
    walk = Walk(env, sheets)
    walk.part("LM2596-S")
    walk.part("LM2596-T")
    [document] = docs(env)
    assert document["document_key"] == key_of(env) and document["title"] == "LM2596 datasheet"
    assert "external_id" not in document["metadata"]
    assert sheets.requests == [URL] and len(launched) == 1
    assert rows(env) == {p: [(key_of(env), "queued", None)] for p in ("LM2596-S", "LM2596-T")}
    assert (walk.counters.documents_discovered, walk.counters.documents_queued) == (1, 1)

    later = Walk(env, sheets)  # a third part on a later sync, then the first two again: one request
    later.part("LM2596-SX")
    later.part("LM2596-S")
    later.part("LM2596-T")
    assert sheets.requests == [URL, URL] and sheets.downloads == 1
    assert len(docs(env)) == 1 and len(launched) == 1 and later.counters.documents_queued == 0
    assert docs(env)[0]["latest_version"] == 1 and len(rows(env)) == 3


def test_the_title_does_not_change_with_the_part_that_hands_the_sheet_in(env, launched, sheets):
    Walk(env, sheets).part("LM2596-S")
    sheets.put(URL, "r2")
    Walk(env, sheets).part("TPS5430-A")  # a family sheet under another generic name
    [document] = docs(env)
    assert document["title"] == "LM2596 datasheet" and document["latest_version"] == 2


def test_a_changed_datasheet_makes_one_new_version_not_one_per_part(env, launched, sheets):
    walk = Walk(env, sheets)
    for name in ("LM2596-S", "LM2596-T", "LM2596-SX"):
        walk.part(name)
    sheets.put(URL, "r2")
    again = Walk(env, sheets)
    for name in ("LM2596-S", "LM2596-T", "LM2596-SX"):
        again.part(name)
    [document] = docs(env)
    assert document["latest_version"] == 2 and len(launched) == 2 and sheets.downloads == 2
    assert again.counters.documents_queued == 1
    assert scalar(env, "SELECT count(DISTINCT content_hash) FROM kb_entity_documents WHERE tenant_id = :t") == 1
    assert scalar(
        env, "SELECT count(*) FROM kb_entity_documents WHERE tenant_id = :t AND content_hash = :h",
        h=document["content_hash"],
    ) == 3


def test_a_part_that_moves_keeps_the_document_the_others_use_until_the_last_one_leaves(env, launched, sheets):
    walk = Walk(env, sheets)
    walk.part("LM2596-S")
    walk.part("LM2596-T")
    moved = Walk(env, sheets)
    moved.part("LM2596-S", OTHER)
    assert sorted(d["document_key"] for d in docs(env)) == sorted([key_of(env), key_of(env, OTHER)])
    assert rows(env) == {
        "LM2596-S": [(key_of(env, OTHER), "queued", None)], "LM2596-T": [(key_of(env), "queued", None)],
    }
    moved.part("LM2596-T", OTHER)
    assert [d["document_key"] for d in docs(env)] == [key_of(env, OTHER)]


def test_removing_one_of_two_parts_keeps_the_document(env, launched, sheets):
    walk = Walk(env, sheets)
    first, second = walk.part("LM2596-S"), walk.part("LM2596-T")
    walk.facade.remove_document(first, key_of(env), delete=True)
    assert [d["document_key"] for d in docs(env)] == [key_of(env)] and list(rows(env)) == ["LM2596-T"]
    walk.facade.remove_document(second, key_of(env), delete=True)
    assert docs(env) == [] and rows(env) == {}


def test_without_the_command_a_sync_merges_the_old_copies_of_a_url_without_a_new_ingest(env, launched, sheets):
    old = OldWalk(env, sheets)
    for name in ("LM2596-S", "LM2596-T", "LM2596-SX"):
        old.part(name)
    ready(env)
    before = len(launched)
    sheets.requests.clear()
    Walk(env, sheets).part("LM2596-T")
    [document] = docs(env)
    assert document["document_key"] == key_of(env) and document["latest_version"] == 1
    assert "external_id" not in document["metadata"]
    assert len(launched) == before and sheets.requests == [URL] and sheets.downloads == 0
    assert rows(env) == {p: [(key_of(env), "queued", None)] for p in ("LM2596-S", "LM2596-SX", "LM2596-T")}


def test_an_old_copy_that_is_not_ready_is_replaced_and_let_go_part_by_part(env, launched, sheets):
    old = OldWalk(env, sheets)
    old.part("LM2596-S")
    old.part("LM2596-T")
    with env.engine.begin() as conn:
        conn.execute(text("UPDATE kb_documents SET status = 'failed' WHERE tenant_id = :t"), {"t": env.tenant})
    Walk(env, sheets).part("LM2596-S")
    keys = [d["document_key"] for d in docs(env)]
    assert key_of(env) in keys and len(keys) == 2  # T's copy stays until T is visited
    Walk(env, sheets).part("LM2596-T")
    assert [d["document_key"] for d in docs(env)] == [key_of(env)]


def test_a_part_refused_for_lack_of_room_is_handed_in_when_there_is_room(env, launched, sheets, monkeypatch):
    monkeypatch.setattr(knowledge, "MAX_DOCUMENTS_PER_KNOWLEDGE_BASE", 0)
    with pytest.raises(Exception, match="document limit"):
        Walk(env, sheets).part("LM2596-S")
    assert rows(env)["LM2596-S"] == [(key_of(env), "failed", "kb_capacity")]
    monkeypatch.setattr(knowledge, "MAX_DOCUMENTS_PER_KNOWLEDGE_BASE", 10)
    Walk(env, sheets).part("LM2596-S")
    assert rows(env)["LM2596-S"] == [(key_of(env), "queued", None)] and len(docs(env)) == 1


def test_a_full_knowledge_base_still_takes_a_shared_sheet_it_already_holds(env, launched, sheets, monkeypatch):
    old = OldWalk(env, sheets)
    old.part("LM2596-S")
    ready(env)
    monkeypatch.setattr(knowledge, "MAX_DOCUMENTS_PER_KNOWLEDGE_BASE", 1)
    Walk(env, sheets).part("LM2596-T")
    assert rows(env) == {p: [(key_of(env), "queued", None)] for p in ("LM2596-S", "LM2596-T")}


def test_the_source_reads_count_documents_not_links(env, launched, sheets):
    walk = Walk(env, sheets)
    walk.part("LM2596-S")
    walk.part("LM2596-T")
    [source] = get_knowledge_base(env.engine, env.tenant, env.kb_id)["sources_list"]
    assert source["documents"] == 1


def test_what_a_walk_already_confirmed_counts_from_the_walks_start(env):
    since = sync._checked_since(env.tenant, str(uuid.uuid4()), {"walk_started_at": "2026-01-02T03:04:05+00:00"})
    assert since is not None and since.isoformat() == "2026-01-02T03:04:05+00:00"
    run_id = str(uuid.uuid4())
    env.rt.run_store.create_kb_source_sync_run(env.tenant, uuid.UUID(run_id), env.source.id, {"mode": "full"})
    row = env.syncs.create(env.tenant, str(uuid.uuid4()), env.source.id, run_id, "full", "hash")
    assert sync._checked_since(env.tenant, run_id, {}) == row.started_at


# --------------------------------------------------------------------------------------- the command


@pytest.fixture
def duplicates(env, launched, sheets):
    old = OldWalk(env, sheets)
    for name in ("LM2596-S", "LM2596-T", "LM2596-SX"):
        old.part(name)
    for name in ("LM317-A", "LM317-B"):
        old.part(name, OTHER)
    ready(env)
    return env


def run_command(env, capsys, *extra: str) -> tuple[int, str]:
    code = dedupe.main(["--tenant", env.tenant, "--source", env.source.id, *extra], engine=env.engine)
    out = capsys.readouterr()
    return code, out.out + out.err


def test_the_command_counts_without_apply_and_merges_with_it(duplicates, launched, capsys):
    env, before = duplicates, len(launched)
    code, out = run_command(env, capsys)
    assert code == 0 and len(docs(env)) == 5
    assert "urls: 2" in out and "documents: 5" in out and "to delete: 3" in out and "nothing was changed" in out
    assert "LM2596" not in out and "docs.example.com" not in out  # counts only

    code, out = run_command(env, capsys, "--apply")
    assert code == 0 and "deleted: 3" in out
    assert sorted(d["document_key"] for d in docs(env)) == sorted([key_of(env), key_of(env, OTHER)])
    assert all(d["latest_version"] == 1 for d in docs(env)) and len(launched) == before
    assert len(rows(env)) == 5 and all(len(r) == 1 for r in rows(env).values())
    code, out = run_command(env, capsys, "--apply")
    assert code == 0 and "deleted: 0" in out


def test_the_command_stopped_halfway_can_be_run_again(duplicates, capsys, monkeypatch):
    env = duplicates
    real = dedupe.SharedDocumentStore.consolidate
    done = []

    def one_then_die(self, *args, **kw):
        if done:
            raise KeyboardInterrupt
        done.append(1)
        return real(self, *args, **kw)

    monkeypatch.setattr(dedupe.SharedDocumentStore, "consolidate", one_then_die)
    with pytest.raises(KeyboardInterrupt):
        run_command(env, capsys, "--apply")
    assert len(docs(env)) in (3, 4)  # one URL merged, the other untouched
    monkeypatch.setattr(dedupe.SharedDocumentStore, "consolidate", real)
    code, _ = run_command(env, capsys, "--apply")
    assert code == 0 and len(docs(env)) == 2


def test_the_command_refuses_while_a_sync_of_the_source_runs(duplicates, capsys):
    env = duplicates
    run_id = uuid.uuid4()
    env.rt.run_store.create_kb_source_sync_run(env.tenant, run_id, env.source.id, {"mode": "full"})
    env.syncs.create(env.tenant, str(uuid.uuid4()), env.source.id, str(run_id), "full", "hash")
    code, out = run_command(env, capsys, "--apply")
    assert code == 2 and "sync" in out and len(docs(env)) == 5
    env.rt.run_store.finish_with_end(env.tenant, run_id, "completed", "{}", None, end_data={})
    code, _ = run_command(env, capsys, "--apply")
    assert code == 0 and len(docs(env)) == 2


def test_the_command_refuses_an_unknown_source_and_a_repository_source(env, capsys):
    assert dedupe.main(["--tenant", env.tenant, "--source", str(uuid.uuid4())], engine=env.engine) == 1
    repo = env.sources.create(
        env.tenant, knowledge_base_id=env.kb_id, connection_id=env.connection.id, name="repo",
        kind="repository_docs", provider="github", config={},
    )
    assert dedupe.main(["--tenant", env.tenant, "--source", repo.id], engine=env.engine) == 1


@pytest.mark.parametrize("which", ["the copy that stays", "a copy that goes"])
def test_the_command_merges_copies_when_one_is_in_the_blob_store(duplicates, capsys, tmp_path, monkeypatch, which):
    env = duplicates
    store = FsBlobStore(tmp_path / "blobs")
    monkeypatch.setattr(attachments, "_store", store)
    with env.engine.connect() as conn:  # the copies of URL, newest first: the first one stays
        ids = [str(i) for i in conn.execute(text(
            "SELECT id FROM kb_documents WHERE tenant_id = :t AND source_url = :u ORDER BY updated_at DESC, id"),
            {"t": env.tenant, "u": URL}).scalars()]
    moved = ids[0] if which == "the copy that stays" else ids[-1]
    move_document(env.kb, env.tenant, moved)

    code, out = run_command(env, capsys, "--apply")
    assert code == 0 and "deleted: 3" in out
    document = env.kb.get_document(env.tenant, env.kb_id, key_of(env), include_content=True)
    assert (document["content"] is None) is (moved == ids[0])
    assert base64.b64decode(load_content(document)["content"]) == sheets_bytes(URL, "r1")
