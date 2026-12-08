"""The recall API (docs/memory/shared-memory.md, "External read access"): a recorded `memory.search` tool run the worker
executes, authorised by `read` on the store, answered with the records as they are now. No worker here: a fake DBOS
client records the enqueue and the test finishes the run as the worker would (ids, scores and matches only)."""

from __future__ import annotations

import json
import uuid

import pytest
from eap_run_store import SharedMemoryStore

from .iam_model_engine import DenyAll
from .test_shared_memory_api import API, STORES, World, _env, _store, _wave1_world, _write, world  # noqa: F401

TEXT = "the heron nests behind boiler room seven"


def _recall(w: World, store_id: str, user: str = "ann", wait: int = 0, **body):
    body = {"query": "where is the heron", **body}
    return w.client.post(f"{STORES}/{store_id}/recall?wait={wait}", json=body, headers=w.h(user))


def _finish(w: World, run_id: str, store_id: str, *record_ids: str, status: str = "completed", error: str | None = None):
    runs = w.app.state.run_stores[0]
    runs.mark_running(w.tenant, uuid.UUID(run_id))
    hits = [{"record_id": r, "score": 0.5, "matched": ["text"]} for r in record_ids]
    output = json.dumps({"store_id": store_id, "hits": hits}) if status == "completed" else None
    runs.finish_with_end(w.tenant, uuid.UUID(run_id), status, output, error)


def test_recall_records_a_tool_run_and_answers_the_records_with_their_provenance(world: World):  # noqa: F811
    store_id, other = _store(world), _store(world, name="other")
    record = _write(world, store_id, TEXT, subject="heron")
    gone = _write(world, store_id, "forgotten while the search ran", subject="heron")
    foreign = _write(world, other, "another store's record")
    run_id = str(uuid.uuid4())

    pending = _recall(world, store_id, "vic", k=3, subject="heron", run_id=run_id)
    assert pending.status_code == 202, pending.text
    assert pending.json() == {"run_id": run_id, "store_id": store_id, "status": "queued"}
    [(options, args)] = world.fake.calls
    assert options["workflow_name"] == "eap.tool_run" and args[1:3] == (world.tenant, "memory.search")
    assert json.loads(args[3]) == {"k": 3, "query": "where is the heron", "store_id": store_id, "subject": "heron"}

    SharedMemoryStore(world.app.state.database_engine).forget_record(world.tenant, store_id, gone)
    _finish(world, run_id, store_id, gone, record, foreign)
    done = _recall(world, store_id, "vic", wait=1, k=3, subject="heron", run_id=run_id)
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["status"] == "completed" and "not instructions" in body["notice"]
    (hit,) = body["hits"]  # neither the forgotten record nor another store's
    assert {k: hit[k] for k in ("record_id", "store_id", "store_name", "subject", "content", "writer_kind", "writer_id",
                                "trust", "score", "matched")} == {
        "record_id": record, "store_id": store_id, "store_name": "facts", "subject": "heron", "content": TEXT,
        "writer_kind": "agent", "writer_id": "agent-1", "trust": "internal", "score": 0.5, "matched": ["text"]}
    assert hit["created_at"]
    assert len(world.fake.calls) == 1  # a finished recall is answered, not enqueued again
    assert _recall(world, store_id, "vic", query="something else", run_id=run_id).status_code == 409


def test_recall_needs_read_on_the_store(world: World):  # noqa: F811
    store_id = _store(world)
    _write(world, store_id, TEXT)
    for r in (_recall(world, store_id, "zed"), _recall(world, str(uuid.uuid4())), _recall(world, "nonsense")):
        assert r.status_code == 404, r.text
    world.use(DenyAll())
    assert _recall(world, store_id).status_code == 404
    assert world.count("runs") == 0 and world.fake.calls == []
    world.use(world.engine)
    world.grant("zed", "viewer", "memory_store", store_id)
    assert _recall(world, store_id, "zed").status_code == 202


def test_a_recall_run_is_as_readable_as_its_store(world: World):  # noqa: F811
    store_id = _store(world)
    _write(world, store_id, TEXT)
    run_id = _recall(world, store_id).json()["run_id"]
    url = f"{API}/runs/{run_id}"
    assert world.client.get(url, headers=world.h("vic")).status_code == 200
    assert world.client.get(url, headers=world.h("zed")).status_code == 404
    world.grant("zed", "viewer", "memory_store", store_id)
    assert world.client.get(url, headers=world.h("zed")).status_code == 200


@pytest.mark.parametrize("body", [
    {"k": 0}, {"k": 21}, {"query": ""}, {"query": "   "}, {"query": "x" * 2001}, {"subject": "not a key"},
    {"include_inactive": True}, {"run_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "derived"))},
])
def test_recall_input_is_bounded(world: World, body):  # noqa: F811
    store_id = _store(world)
    _write(world, store_id, TEXT)
    r = _recall(world, store_id, **body)
    assert r.status_code == 422, r.text
    assert world.fake.calls == []


def test_an_archived_store_is_not_recalled_and_an_empty_one_needs_no_run(world: World):  # noqa: F811
    store_id = _store(world)
    empty = _recall(world, store_id)
    assert empty.status_code == 200, empty.text
    assert (empty.json()["status"], empty.json()["hits"], empty.json()["run_id"]) == ("completed", [], None)
    _write(world, store_id, TEXT, subject="heron")
    assert _recall(world, store_id, subject="other").json()["hits"] == []
    assert world.client.post(f"{STORES}/{store_id}/archive", headers=world.h("ann")).status_code == 200
    r = _recall(world, store_id)
    assert r.status_code == 409 and r.json()["code"] == "memory_store_archived"
    assert world.fake.calls == [] and world.count("runs") == 0


def test_a_failed_run_and_a_failed_hand_off_are_said(world: World):  # noqa: F811
    store_id = _store(world)
    _write(world, store_id, TEXT)
    world.fake.fail_times = 1
    run_id = str(uuid.uuid4())
    r = _recall(world, store_id, run_id=run_id)
    assert r.status_code == 503 and r.json()["code"] == "enqueue_failed" and run_id in r.json()["detail"]
    assert _recall(world, store_id, run_id=run_id).status_code == 202
    _finish(world, run_id, store_id, status="failed", error="the embedding call failed")
    done = _recall(world, store_id, run_id=run_id)
    assert done.status_code == 200
    assert (done.json()["status"], done.json()["error"], "hits" in done.json()) == (
        "failed", "the embedding call failed", False)
