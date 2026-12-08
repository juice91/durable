"""SharedMemoryStore: the resource, append-only records, supersede and forget, idempotent writes, hybrid recall, tenant
isolation and the deletion of a person's data (docs/memory/shared-memory.md)."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url

from eap_db.testing import SCHEMA_ENV, create_migrated_schema, drop_schema
from eap_run_store import (
    EventLog,
    MemoryEvent,
    MemoryStore,
    RecordWriter,
    RevisionMismatch,
    RunNotFound,
    RunStore,
    SharedMemoryRecordNotFound,
    SharedMemoryStore,
    SharedMemoryStoreArchived,
    SharedMemoryStoreNameConflict,
    SharedMemoryStoreNotFound,
    SupersedeConflict,
)
from eap_run_store import ann as ann_module
from eap_run_store import shared_memory as shared_module
from eap_run_store.agent_checks import check_publishable
from eap_run_store.definition_errors import DefinitionError
from eap_run_store.knowledge import vector_literal
from eap_schemas import AgentSpec

from .conftest import DATABASE_URL
from .test_knowledge_store import vec
from .test_knowledge_store_concurrency import interleave
from .test_memory_store import add_turn, cleanup_tenant, conversation, run_of

pytestmark = pytest.mark.skipif(
    not os.environ.get(SCHEMA_ENV), reason="needs the eap_db pytest plugin's migrated schema (dev Postgres)"
)

DIMS = 768
MODEL = "test:hash768"


@pytest.fixture
def memory(engine):
    return SharedMemoryStore(engine)


@pytest.fixture
def runs(engine):
    return RunStore(engine)


@pytest.fixture
def tenant():
    return f"smem_t_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def agent():
    return str(uuid.uuid4())


@pytest.fixture(autouse=True)
def _cleanup(engine, tenant):
    yield
    for name in (tenant, tenant + "_b"):
        wipe(engine, name)


def wipe(engine, tenant: str) -> None:
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM memory_records WHERE tenant_id = :t"), {"t": tenant})
        conn.execute(text("DELETE FROM memory_stores WHERE tenant_id = :t"), {"t": tenant})
        conn.execute(text("DELETE FROM memory_forget_watermarks WHERE tenant_id = :t"), {"t": tenant})
    cleanup_tenant(engine, tenant)


def make_store(memory, tenant, name="facts", **kw):
    return memory.create(tenant, name=name, embedding_model=MODEL, dimensions=DIMS, **kw)


def write(memory, tenant, store, content, *, agent="agent-1", key=None, hot=(1,), **kw):
    kw.setdefault("writer", RecordWriter("agent", agent))
    return memory.remember(
        tenant, store["id"], content=content, embedding=vec(DIMS, *hot), embedding_model=MODEL,
        idempotency_key=key or uuid.uuid4().hex, **kw,
    )


def active(memory, tenant, store, **kw):
    return [r["content"] for r in memory.list_records(tenant, store["id"], **kw)[0]]


def recall(memory, tenant, stores, query, *, hot=(1,), k=5):
    return memory.recall(tenant, [s["id"] for s in stores], query=query, vectors={MODEL: vec(DIMS, *hot)}, k=k)


# ----------------------------------------------------------------------------------------- stores


def test_a_store_is_created_listed_updated_with_its_revision_and_archived(memory, tenant):
    store = make_store(memory, tenant, description="d", created_by="u1")
    assert (store["name"], store["revision"], store["archived"], store["dimensions"]) == ("facts", 1, False, DIMS)
    assert memory.get(tenant, store["id"]) == store
    with pytest.raises(SharedMemoryStoreNameConflict):
        make_store(memory, tenant)

    renamed = memory.update(tenant, store["id"], name="notes", expected_revision=1)
    assert (renamed["name"], renamed["description"], renamed["revision"]) == ("notes", "d", 2)
    with pytest.raises(RevisionMismatch):
        memory.update(tenant, store["id"], description=None, expected_revision=1)
    assert memory.update(tenant, store["id"], description=None)["description"] is None

    archived = memory.archive(tenant, store["id"])
    assert archived["archived"] and memory.archive(tenant, store["id"])["revision"] == archived["revision"]
    again = make_store(memory, tenant, "notes")  # an archived store frees its name
    assert [s["id"] for s in memory.list(tenant)] == [again["id"]]
    assert {s["id"] for s in memory.list(tenant, include_archived=True)} == {again["id"], store["id"]}
    assert memory.list(tenant, ids=[]) == []
    assert [s["id"] for s in memory.list(tenant, include_archived=True, ids=[store["id"], "not-an-id"])] == [store["id"]]


def test_every_read_and_write_is_filtered_by_tenant(memory, tenant, engine):
    store = make_store(memory, tenant)
    record = write(memory, tenant, store, "the build runs on fridays").record
    other = tenant + "_b"
    theirs = make_store(memory, other)

    assert memory.list(other) == [theirs]
    for call in (
        lambda: memory.get(other, store["id"]),
        lambda: memory.update(other, store["id"], name="x"),
        lambda: memory.archive(other, store["id"]),
        lambda: memory.list_records(other, store["id"]),
        lambda: write(memory, other, store, "intruder"),
    ):
        with pytest.raises(SharedMemoryStoreNotFound):
            call()
    for store_id in (store["id"], theirs["id"]):
        with pytest.raises(SharedMemoryRecordNotFound):
            memory.get_record(other, theirs["id"] if store_id == theirs["id"] else theirs["id"], record["id"])
    with pytest.raises(SharedMemoryRecordNotFound):
        memory.forget_record(other, theirs["id"], record["id"])
    with pytest.raises(SharedMemoryRecordNotFound):
        write(memory, other, theirs, "takeover", supersedes=record["id"])
    assert recall(memory, other, [store, theirs], "build fridays") == []
    assert memory.stores_with_records(other, [store["id"]]) == set()
    assert active(memory, tenant, store) == ["the build runs on fridays"]


# ----------------------------------------------------------------------------------------- records


def test_a_write_keeps_provenance_derived_from_the_run(memory, runs, tenant, agent):
    store = make_store(memory, tenant)
    conv = conversation(runs, tenant, agent, resource="ana", turns=2)
    run = run_of(runs.engine, tenant, conv, 2)
    done = write(
        memory, tenant, store, "ana likes tea", agent=agent, subject="ana", run_id=run,
        source={"kb_documents": ["d1"]},
    )
    assert done.created and done.superseded_id is None
    r = done.record
    assert (r["writer_kind"], r["writer_id"], r["run_id"], r["conversation_id"], r["turn"], r["resource_id"]) == (
        "agent", agent, run, conv, 2, "ana")
    assert (r["subject"], r["trust"], r["source"], r["active"]) == ("ana", "internal", {"kb_documents": ["d1"]}, True)
    with pytest.raises(RunNotFound):  # a run of another agent never lends its provenance
        write(memory, tenant, store, "forged", agent="someone-else", run_id=run)
    with pytest.raises(RunNotFound):
        write(memory, tenant, store, "forged", agent=agent, run_id=str(uuid.uuid4()))


@pytest.mark.parametrize(
    "bad",
    [{"content": "  "}, {"content": "x" * 5000}, {"subject": "has space"}, {"subject": ".."}, {"trust": "friend"}],
)
def test_bad_writes_are_refused(memory, tenant, bad):
    store = make_store(memory, tenant)
    with pytest.raises(ValueError):
        write(memory, tenant, store, bad.pop("content", "ok"), **bad)
    assert active(memory, tenant, store) == []


def test_a_write_with_another_model_or_into_an_archived_store_is_refused(memory, tenant):
    store = make_store(memory, tenant)
    with pytest.raises(ValueError):
        memory.remember(
            tenant, store["id"], content="x", embedding=vec(1024, 1), embedding_model=MODEL,
            writer=RecordWriter("agent", "a"), idempotency_key="k",
        )
    memory.archive(tenant, store["id"])
    with pytest.raises(SharedMemoryStoreArchived):
        write(memory, tenant, store, "late")


def test_a_replayed_write_returns_the_first_record_and_writes_nothing(memory, runs, engine, tenant, agent):
    store = make_store(memory, tenant)
    conv = conversation(runs, tenant, agent, turns=1)
    run = run_of(engine, tenant, conv, 1)
    old = write(memory, tenant, store, "v1", agent=agent).record
    event_ = MemoryEvent(run_id=run, event_key="memory:shared:call-1", data={"scope": "shared"})

    def go():
        return write(
            memory, tenant, store, "v2", agent=agent, key="smem:run:call-1", run_id=run, supersedes=old["id"],
            event=event_,
        )

    first, again = go(), go()
    assert (first.created, again.created) == (True, False)
    assert again.record["id"] == first.record["id"] and again.superseded_id == old["id"]
    assert memory.find_write(tenant, store["id"], "smem:run:call-1").record["id"] == first.record["id"]
    assert memory.find_write(tenant, store["id"], "smem:run:other") is None
    assert active(memory, tenant, store, include_inactive=True) == ["v2", "v1"]
    events = [e for e in EventLog(engine).list_events(tenant, run) if e.type == "memory_updated"]
    assert len(events) == 1
    assert events[0].data == {
        "scope": "shared", "action": "superseded", "store_id": store["id"], "record_id": first.record["id"],
        "superseded_id": old["id"],
    }


def test_supersede_replaces_in_one_transaction(memory, engine, tenant):
    store = make_store(memory, tenant)
    old = write(memory, tenant, store, "the office is in Taipei").record
    done = write(memory, tenant, store, "the office is in Tainan", supersedes=old["id"])
    assert done.superseded_id == old["id"]
    before = memory.get_record(tenant, store["id"], old["id"])
    assert before["superseded_by"] == done.record["id"] and before["invalidated_at"] is not None
    assert not before["active"] and active(memory, tenant, store) == ["the office is in Tainan"]

    with pytest.raises(SupersedeConflict) as conflict:
        write(memory, tenant, store, "the office is in Hsinchu", supersedes=old["id"])
    assert conflict.value.superseded_by == done.record["id"]
    elsewhere = make_store(memory, tenant, "other")
    with pytest.raises(SharedMemoryRecordNotFound):  # the target must be in the same store
        write(memory, tenant, elsewhere, "x", supersedes=done.record["id"])
    with pytest.raises(SharedMemoryRecordNotFound):
        write(memory, tenant, store, "x", supersedes="not-an-id")
    assert active(memory, tenant, store, include_inactive=True) == ["the office is in Tainan", "the office is in Taipei"]


def test_a_failed_supersede_changes_nothing(memory, tenant, monkeypatch):
    store = make_store(memory, tenant)
    old = write(memory, tenant, store, "v1").record

    def boom(*_a, **_k):
        raise RuntimeError("the event could not be appended")

    monkeypatch.setattr(shared_module, "_append_event", boom)
    with pytest.raises(RuntimeError):
        write(memory, tenant, store, "v2", supersedes=old["id"])
    assert memory.get_record(tenant, store["id"], old["id"])["active"]
    assert active(memory, tenant, store, include_inactive=True) == ["v1"]


def test_of_two_concurrent_supersedes_one_wins_and_the_other_gets_a_conflict(memory, engine, tenant):
    store = make_store(memory, tenant)
    old = write(memory, tenant, store, "v1").record

    def supersede(content):
        def call():
            try:
                return write(memory, tenant, store, content, supersedes=old["id"])
            except SupersedeConflict as exc:
                return exc

        return call

    first, second = interleave(
        engine, ("first", supersede("first")), ("FROM memory_records", "FOR UPDATE"), ("second", supersede("second")),
        blocks=True,
    )
    assert isinstance(second, SupersedeConflict) and second.superseded_by == first.record["id"]
    assert active(memory, tenant, store) == ["first"]


def test_forget_leaves_a_tombstone(memory, tenant):
    store = make_store(memory, tenant)
    record = write(memory, tenant, store, "obsolete").record
    done = memory.forget_record(tenant, store["id"], record["id"])
    assert done.changed and done.record["invalidated_at"] is not None and done.record["content"] == "obsolete"
    assert not memory.forget_record(tenant, store["id"], record["id"]).changed
    assert active(memory, tenant, store) == [] and active(memory, tenant, store, include_inactive=True) == ["obsolete"]
    with pytest.raises(SupersedeConflict):
        write(memory, tenant, store, "revived", supersedes=record["id"])


def test_records_are_listed_newest_first_in_pages_and_filtered_by_subject(memory, tenant):
    store = make_store(memory, tenant)
    for n in range(5):
        write(memory, tenant, store, f"r{n}", subject="odd" if n % 2 else None)
    page, cursor = memory.list_records(tenant, store["id"], limit=2)
    seen = [r["content"] for r in page]
    while cursor:
        page, cursor = memory.list_records(tenant, store["id"], limit=2, cursor=cursor)
        seen += [r["content"] for r in page]
    assert seen == ["r4", "r3", "r2", "r1", "r0"]
    assert active(memory, tenant, store, subject="odd") == ["r3", "r1"]


# ------------------------------------------------------------------------------------------ recall


def test_recall_merges_a_lexical_only_and_a_semantic_only_match(memory, tenant):
    store = make_store(memory, tenant)
    write(memory, tenant, store, "zebra quarantine protocol", hot=(7,))  # words match, vector does not
    write(memory, tenant, store, "unrelated wording entirely", hot=(1,))  # vector matches, no word does
    write(memory, tenant, store, "background noise", hot=(9,))
    hits = recall(memory, tenant, [store], "what is the zebra protocol", hot=(1,), k=2)
    assert {h["content"] for h in hits} == {"zebra quarantine protocol", "unrelated wording entirely"}
    by_content = {h["content"]: h for h in hits}
    assert "text" in by_content["zebra quarantine protocol"]["matched"]
    assert by_content["unrelated wording entirely"]["matched"] == ["semantic"]
    assert hits == sorted(hits, key=lambda h: -h["score"])


def test_recall_returns_provenance_over_the_given_stores_only_and_skips_inactive_records(memory, tenant):
    one, two, hidden = (make_store(memory, tenant, n) for n in ("one", "two", "hidden"))
    old = write(memory, tenant, one, "deploys happen monday").record
    write(memory, tenant, one, "deploys happen tuesday", supersedes=old["id"], writer=RecordWriter("agent", "a2"))
    gone = write(memory, tenant, two, "deploys happen never").record
    memory.forget_record(tenant, two["id"], gone["id"])
    write(memory, tenant, two, "deploys need a ticket")
    write(memory, tenant, hidden, "deploys are secret")

    hits = recall(memory, tenant, [one, two], "deploys")
    assert {h["content"] for h in hits} == {"deploys happen tuesday", "deploys need a ticket"}
    hit = next(h for h in hits if h["store_id"] == one["id"])
    assert (hit["store_name"], hit["writer_kind"], hit["writer_id"], hit["trust"]) == ("one", "agent", "a2", "internal")
    assert hit["created_at"] is not None and "embedding" not in hit
    assert len(recall(memory, tenant, [one, two], "deploys", k=1)) == 1
    memory.archive(tenant, one["id"])
    assert {h["store_id"] for h in recall(memory, tenant, [one, two], "deploys")} == {two["id"]}
    assert memory.stores_with_records(tenant, [one["id"], two["id"], hidden["id"]]) == {two["id"], hidden["id"]}
    for bad_k in (0, 21):
        with pytest.raises(ValueError):
            recall(memory, tenant, [two], "deploys", k=bad_k)


def test_recall_without_a_vector_for_a_model_still_searches_the_text(memory, tenant):
    store = make_store(memory, tenant)
    write(memory, tenant, store, "invoices are due on the fifth")
    hits = memory.recall(tenant, [store["id"]], query="invoice due", vectors={}, k=3)
    assert [h["matched"] for h in hits] == [["text"]]
    assert memory.recall(tenant, [store["id"]], query="???", vectors={}, k=3) == []


def _force_index(dbapi_connection, _record):
    with dbapi_connection.cursor() as cur:
        cur.execute("SET enable_sort = off")
        cur.execute("SET enable_seqscan = off")
    dbapi_connection.commit()


@pytest.fixture
def planned():
    """A throwaway schema whose planner walks the shared HNSW index, as on a large table."""
    url = make_url(DATABASE_URL)
    base = url.set(query={k: v for k, v in url.query.items() if k != "options"}).render_as_string(hide_password=False)
    schema = f"eap_test_smemplan_{uuid.uuid4().hex[:8]}"
    engine = create_engine(create_migrated_schema(base, schema, public=True))
    event.listen(engine, "connect", _force_index)
    try:
        yield SharedMemoryStore(engine)
    finally:
        engine.dispose()
        drop_schema(base, schema)


def test_records_unreachable_in_the_shared_index_are_still_recalled(planned, monkeypatch):
    """Another tenant stored 600 copies each of two vectors first: the index alone cannot reach ours."""
    ours, foreign = "smem_ours", "smem_foreign"
    crowd = make_store(planned, foreign)
    with planned.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO memory_records (tenant_id, store_id, content, embedding_model, dimensions, writer_kind,"
                " writer_id, idempotency_key, embedding) VALUES (:t, :s, 'x', :m, 768, 'agent', 'a', :k,"
                " CAST(:v AS public.vector))"
            ),
            [{"t": foreign, "s": crowd["id"], "m": MODEL, "k": f"k{n}", "v": vector_literal(vec(DIMS, *((3,) if n < 600 else (3, 4))))}
             for n in range(1200)],
        )
    store = make_store(planned, ours)
    for n in range(2):
        write(planned, ours, store, f"mine {n}", hot=((3,), (3, 4))[n])
    with planned.engine.begin() as conn:
        conn.execute(text("ANALYZE memory_records"))

    with planned.engine.connect() as conn:  # precondition: the ANN query walks the shared index
        ann = shared_module._near_statements(DIMS)[0]
        params = {"t": ours, "stores": [store["id"]], "model": MODEL, "q": vector_literal(vec(DIMS, 3)), "k": 20}
        plan = "\n".join(conn.execute(text("EXPLAIN " + ann), params).scalars())
    assert f"ix_memory_records_embedding_{DIMS}" in plan, plan

    def hits():
        return planned.recall(ours, [store["id"]], query="???", vectors={MODEL: vec(DIMS, 3)}, k=2)

    with monkeypatch.context() as off:  # precondition: the index alone loses rows, at any scan limit
        off.setattr(shared_module, "EXACT_RECALL_MAX_ROWS", 0)
        off.setattr(ann_module, "HNSW_MAX_SCAN_TUPLES", 10_000_000)
        assert len(hits()) < 2
    assert [h["content"] for h in hits()] == ["mine 0", "mine 1"]


# ------------------------------------------------------------------------------------ person data


def test_forgetting_a_resource_deletes_the_shared_records_that_come_from_it(memory, runs, engine, tenant, agent):
    store = make_store(memory, tenant)
    conv = conversation(runs, tenant, agent, resource="ana", turns=1)
    run = run_of(engine, tenant, conv, 1)
    elsewhere = conversation(runs, tenant, agent, resource="bo", turns=1)
    from_ana = write(memory, tenant, store, "learned from ana", agent=agent, run_id=run).record
    successor = write(
        memory, tenant, store, "rewritten by bo", agent=agent, run_id=run_of(engine, tenant, elsewhere, 1),
        supersedes=from_ana["id"],
    ).record
    older = write(memory, tenant, store, "older fact", agent=agent).record
    write(memory, tenant, store, "ana's correction", agent=agent, run_id=run, supersedes=older["id"])
    write(memory, tenant, store, "about ana", agent="another", subject="ana")
    write(memory, tenant, store, "about bo", agent=agent, subject="bo")

    scoped = MemoryStore(engine).forget_resource(tenant, "ana", agent_id=agent)
    assert scoped.shared_records == 2  # this agent's two writes from ana's conversation, not the other agent's note
    assert active(memory, tenant, store, include_inactive=True) == ["about bo", "about ana", "older fact", "rewritten by bo"]
    kept = memory.get_record(tenant, store["id"], older["id"])
    assert kept["superseded_by"] is None and not kept["active"]  # a deleted correction revives nothing

    assert MemoryStore(engine).forget_resource(tenant, "ana").shared_records == 1
    assert MemoryStore(engine).forget_resource(tenant, "ana").shared_records == 0
    assert active(memory, tenant, store) == ["about bo", "rewritten by bo"]
    assert memory.get_record(tenant, store["id"], successor["id"])["active"]

    late = write(memory, tenant, store, "written after the forget", agent=agent, run_id=run)
    assert late.skipped and late.record is None  # a recovered step of a forgotten turn stores nothing
    assert "written after the forget" not in active(memory, tenant, store)
    add_turn(engine, tenant, agent, conv, 2)
    assert write(memory, tenant, store, "new turn", agent=agent, run_id=run_of(engine, tenant, conv, 2)).created


def test_forgetting_a_resource_stays_in_its_tenant(memory, engine, tenant):
    other = tenant + "_b"
    mine, theirs = make_store(memory, tenant), make_store(memory, other)
    write(memory, tenant, mine, "m", subject="ana")
    write(memory, other, theirs, "t", subject="ana")
    assert MemoryStore(engine).forget_resource(tenant, "ana").shared_records == 1
    assert active(memory, other, theirs) == ["t"]


# ----------------------------------------------------------------------------------------- publish


def test_publishing_needs_every_shared_store_to_be_a_live_one_of_the_tenant(memory, engine, tenant, monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:*")
    monkeypatch.setenv("EAP_ALLOWED_EMBEDDING_MODELS", "test:hash768=768")
    mine, theirs = make_store(memory, tenant), make_store(memory, tenant + "_b")
    other_model = memory.create(tenant, name="old", embedding_model="test:retired", dimensions=DIMS)

    def publish(store_id, *, draft_run=False):
        spec = AgentSpec.model_validate({
            "name": "a", "instructions": "x", "model": {"provider": "test", "name": "echo"},
            "memory": {"shared": [{"store_id": store_id}]},
        })
        with engine.connect() as conn:
            check_publishable(conn, tenant, spec, draft_run=draft_run)

    publish(mine["id"])
    for bad, said in ((theirs["id"], "does not exist"), (str(uuid.uuid4()), "does not exist"),
                      (other_model["id"], "test:retired")):
        with pytest.raises(DefinitionError) as refused:
            publish(bad)
        assert said in str(refused.value.detail)
    memory.archive(tenant, mine["id"])
    with pytest.raises(DefinitionError) as refused:
        publish(mine["id"])
    assert "is archived" in str(refused.value.detail)
    publish(mine["id"], draft_run=True)  # a draft test run: the run's tools say so instead


def test_recall_narrows_to_a_subject_and_reads_back_only_active_records_of_the_store(memory, tenant):
    store, other = make_store(memory, tenant), make_store(memory, tenant, "other")
    ada = write(memory, tenant, store, "prefers dark mode", hot=(1,), subject="customer:1").record
    write(memory, tenant, store, "prefers dark roast", hot=(1,), subject="customer:2")
    write(memory, tenant, store, "prefers dark nights", hot=(1,))
    hits = memory.recall(
        tenant, [store["id"]], query="dark", vectors={MODEL: vec(DIMS, 1)}, k=5, subject="customer:1"
    )
    assert [h["id"] for h in hits] == [ada["id"]]
    assert memory.stores_with_records(tenant, [store["id"]], subject="customer:1") == {store["id"]}
    assert memory.stores_with_records(tenant, [store["id"]], subject="customer:9") == set()
    with pytest.raises(ValueError):
        memory.stores_with_records(tenant, [store["id"]], subject="not a key")

    elsewhere = write(memory, tenant, other, "elsewhere").record
    gone = write(memory, tenant, store, "gone").record
    memory.forget_record(tenant, store["id"], gone["id"])
    found = memory.active_records(tenant, store["id"], [gone["id"], elsewhere["id"], ada["id"], "nonsense"])
    assert list(found) == [ada["id"]] and found[ada["id"]]["content"] == "prefers dark mode"
    assert memory.active_records(f"{tenant}x", store["id"], [ada["id"]]) == {}
