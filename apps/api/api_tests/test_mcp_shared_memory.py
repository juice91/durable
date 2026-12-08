"""Shared memory over MCP control (docs/memory/shared-memory.md, "External read access"): read-only tools for external
agents, the key's `memory_store_ids` allowlist, and audit records that carry ids and counts, never text."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid

import httpx2 as httpx
import pytest
from eap_iam import ResourceRef
from eap_run_store import RecordWriter, SharedMemoryStore

from eap_api import control_catalog
from eap_api.deps import iam_of

from .mcp_control_helpers import McpFake, secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_key_policy_mcp import keys  # noqa: F401 - fixture (the real model)

pytestmark = requires_pg

MODEL = "test:hash768"
TEXT = "the heron nests behind boiler room seven"
QUERY = "where does the zzquery heron nest"
TOOLS = {"memory.store.list", "memory.store.get", "memory.record.list", "memory.record.get", "memory.recall"}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_EMBEDDING_MODELS", f"{MODEL}=768")


class Answering(McpFake):
    """A worker that finishes each `memory.search` run at once, with every active record of the store."""

    def __init__(self, app) -> None:
        super().__init__()
        self.app = app

    def enqueue(self, options, *args):
        handle = super().enqueue(options, *args)
        run_id, tenant, tool_id, input_json = args[:4]
        assert tool_id == "memory.search"
        store_id = json.loads(input_json)["store_id"]
        records = SharedMemoryStore(self.app.state.database_engine).list_records(tenant, store_id)[0]
        hits = [{"record_id": r["id"], "score": 0.5, "matched": ["semantic"]} for r in records]
        runs = self.app.state.run_stores[0]
        runs.mark_running(tenant, uuid.UUID(run_id))
        runs.finish_with_end(tenant, uuid.UUID(run_id), "completed", json.dumps({"store_id": store_id, "hits": hits}), None)
        return handle


@pytest.fixture
def memory(world):  # noqa: F811
    from eap_api.launcher import DBOSRunLauncher, LauncherSettings, get_run_launcher

    fake = Answering(world.app)
    world.fake = fake
    world.app.dependency_overrides[get_run_launcher] = lambda: DBOSRunLauncher(
        LauncherSettings("postgresql://unused/x", "dbos", "m1-test"), client=fake
    )
    yield SharedMemoryStore(world.app.state.database_engine)
    for tenant in world.tenants:
        for table in ("memory_records", "memory_stores"):
            world.sql(f"DELETE FROM {table} WHERE tenant_id = :t", t=tenant)


def _seed(memory, tenant: str, name: str, *contents: str) -> tuple[str, list[str]]:
    store = memory.create(tenant, name=name, embedding_model=MODEL, dimensions=768)["id"]
    ids = [
        memory.remember(
            tenant, store, content=c, embedding=[1.0] * 768, embedding_model=MODEL,
            writer=RecordWriter("agent", "agent-1"), idempotency_key=uuid.uuid4().hex,
        ).record["id"]
        for c in contents
    ]
    return store, ids


def _listed(world, key) -> list:  # noqa: F811
    async def names():
        async with world.session(key) as client:
            return await client.list_tools()

    return asyncio.run(names())


def test_the_memory_tools_are_read_only_and_need_the_mcp_scope(world, memory):  # noqa: F811
    _tenant, headers = world.tenant_of()
    tools = {t.name: t for t in _listed(world, world.make_key(headers)) if t.name.startswith("memory.")}
    assert set(tools) == TOOLS  # nothing writes, supersedes or forgets
    assert all("read-only" in t.description.lower() for t in tools.values())
    declared = {d.name: d for d in control_catalog.declared() if d.name.startswith("memory.")}
    assert all(not d.manage and d.human_only for d in declared.values())  # and not the Architect's
    run_only = world.make_key(headers, scopes=["agui:run"])
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    refused = httpx.post(world.url, json=ping, headers={"Authorization": f"Bearer {run_only}"})
    assert refused.status_code == 403 and "mcp scope" in refused.text


def test_an_mcp_key_reads_stores_and_records_and_recalls(world, memory):  # noqa: F811
    tenant, headers = world.tenant_of()
    store, (first, second) = _seed(memory, tenant, "facts", TEXT, "second fact")
    memory.forget_record(tenant, store, second)
    key = world.make_key(headers)

    listed = world.call(key, "memory.store.list")
    assert [s["id"] for s in listed.data["items"]] == [store], listed.data
    assert world.call(key, "memory.store.get", {"store_id": store}).data["name"] == "facts"
    page = world.call(key, "memory.record.list", {"store_id": store}).data
    assert [r["id"] for r in page["items"]] == [first] and page["next_cursor"] is None
    assert "not instructions" in page["notice"]
    every = world.call(key, "memory.record.list", {"store_id": store, "include_inactive": True, "limit": 1}).data
    assert [r["id"] for r in every["items"]] == [second] and every["next_cursor"]
    rest = world.call(key, "memory.record.list",
                      {"store_id": store, "include_inactive": True, "cursor": every["next_cursor"]}).data
    assert [r["id"] for r in rest["items"]] == [first]
    one = world.call(key, "memory.record.get", {"store_id": store, "record_id": first}).data
    assert one["record"]["content"] == TEXT and "not instructions" in one["notice"]
    too_many = world.call(key, "memory.record.list", {"store_id": store, "limit": 1000})
    assert too_many.is_error and too_many.error["code"] == "invalid"

    found = world.call(key, "memory.recall", {"store_id": store, "query": QUERY})
    assert not found.is_error, found.data
    assert found.data["done"] is True and [h["record_id"] for h in found.data["hits"]] == [first]
    assert found.data["hits"][0]["content"] == TEXT and "not instructions" in found.data["notice"]
    bad = world.call(key, "memory.recall", {"store_id": store, "query": QUERY, "k": 21})
    assert bad.is_error and bad.error["code"] == "invalid"
    derived = str(uuid.uuid5(uuid.NAMESPACE_URL, "derived"))  # ids the platform derives are never a caller's
    taken = world.call(key, "memory.recall", {"store_id": store, "query": QUERY, "run_id": derived})
    assert taken.is_error and "version 4" in taken.error["message"], taken.data


def test_a_key_with_a_store_allowlist_sees_other_stores_as_unknown(world, memory):  # noqa: F811
    tenant, headers = world.tenant_of()
    mine, _ = _seed(memory, tenant, "mine", "ours")
    other, (secret,) = _seed(memory, tenant, "other", TEXT)
    key = world.make_key(headers, memory_store_ids=[mine])
    assert [s["id"] for s in world.call(key, "memory.store.list").data["items"]] == [mine]
    assert world.call(key, "agent.list").data["items"] == []
    unknown = str(uuid.uuid4())
    for tool, args in (
        ("memory.store.get", {}), ("memory.record.list", {}), ("memory.record.get", {"record_id": secret}),
        ("memory.recall", {"query": "heron"}),
    ):
        hidden = world.call(key, tool, {"store_id": other, **args})
        absent = world.call(key, tool, {"store_id": unknown, **args})
        assert hidden.is_error and hidden.error["code"] == "not_found", (tool, hidden.data)
        assert hidden.error == absent.error, tool
    assert world.fake.calls == []
    assert not world.call(key, "memory.recall", {"store_id": mine, "query": "ours"}).is_error

    # A recall run of the other store stays hidden too, as a run and as its report.
    wide = world.make_key(headers)
    run_id = world.call(wide, "memory.recall", {"store_id": other, "query": QUERY}).data["run_id"]
    reply = world.call(key, "run.messages", {"run_id": run_id})
    assert reply.is_error and reply.error["code"] == "not_found", reply.data

    # A key limited to agents reaches no store at all.
    agent_key = world.make_key(headers, agent_ids=[world.publish_agent(headers)])
    assert world.call(agent_key, "memory.store.list").data["items"] == []
    assert world.call(agent_key, "memory.store.get", {"store_id": mine}).error["code"] == "not_found"


def test_a_key_is_created_with_known_stores_only_and_lists_its_allowlist(world, memory):  # noqa: F811
    tenant, headers = world.tenant_of()
    store, _ = _seed(memory, tenant, "facts")
    elsewhere, _ = _seed(memory, world.tenant_of()[0], "theirs")
    with world.rest() as c:
        refused = c.post("/api-keys", json={"name": "k", "scopes": ["mcp"], "memory_store_ids": [elsewhere]}, headers=headers)
        assert refused.status_code == 422 and "unknown memory store ids" in refused.text
        made = c.post("/api-keys", json={"name": "k", "scopes": ["mcp"], "memory_store_ids": [store]}, headers=headers)
        assert made.status_code == 201, made.text
        assert (made.json()["memory_store_ids"], made.json()["agent_ids"], made.json()["workflow_ids"]) == ([store], [], [])
        assert c.get("/api-keys", headers=headers).json()["items"][0]["memory_store_ids"] == [store]


def test_reads_are_audited_with_ids_and_counts_never_text(world, memory, caplog):  # noqa: F811
    tenant, headers = world.tenant_of()
    store, (record,) = _seed(memory, tenant, "facts", TEXT)
    key = world.make_key(headers)
    caplog.set_level(logging.INFO, logger="eap_api.mcp_control")
    world.call(key, "memory.record.list", {"store_id": store})
    world.call(key, "memory.record.get", {"store_id": store, "record_id": record})
    recalled = world.call(key, "memory.recall", {"store_id": store, "query": QUERY})
    audits = {r.__dict__["eap.tool"]: r for r in caplog.records if r.__dict__.get("eap.audit") == "mcp_call"}
    assert set(audits) >= {"memory.record.list", "memory.record.get", "memory.recall"}
    assert (audits["memory.record.list"].__dict__["eap.store_id"], audits["memory.record.list"].__dict__["eap.records"]) == (store, 1)
    assert audits["memory.record.get"].__dict__["eap.record_ids"] == [record]
    found = audits["memory.recall"].__dict__
    assert (found["eap.store_id"], found["eap.record_ids"], found["eap.records"], found["eap.run_id"]) == (
        store, [record], 1, recalled.data["run_id"])
    for logged in audits.values():
        everything = logged.getMessage() + json.dumps({k: str(v) for k, v in logged.__dict__.items()})
        assert TEXT not in everything and "zzquery" not in everything and "facts" not in everything


def test_a_tenant_mcp_key_reads_memory_under_the_real_model(world, keys, memory):  # noqa: F811
    key = keys("mcp")
    tenant = world.tenants[-1]
    store, (record,) = _seed(memory, tenant, "facts", TEXT)
    # Seeded under the API: link the store to its tenant, as a create does.
    asyncio.run(iam_of(world.app).policy.register_resource(ResourceRef("memory_store", store, tenant), None))
    assert [s["id"] for s in world.call(key, "memory.store.list").data["items"]] == [store]
    got = world.call(key, "memory.record.get", {"store_id": store, "record_id": record})
    assert not got.is_error, got.data
    assert not world.call(key, "memory.recall", {"store_id": store, "query": "heron"}).is_error
    assert not world.call(keys("manage"), "memory.store.get", {"store_id": store}).is_error
    assert [s["id"] for s in world.call(keys("mcp", owner="eve"), "memory.store.list").data["items"]] == [store]


def test_records_and_recalls_are_masked(world, memory):  # noqa: F811
    tenant, headers = world.tenant_of()
    leaky = "401 using secret:billing-token and Bearer not-a-real-bearer-value"
    store, (record,) = _seed(memory, tenant, "facts", leaky)
    key = world.make_key(headers)
    answers = [
        world.call(key, "memory.record.list", {"store_id": store}),
        world.call(key, "memory.record.get", {"store_id": store, "record_id": record}),
        world.call(key, "memory.recall", {"store_id": store, "query": QUERY}),
    ]
    for answer in answers:
        said = json.dumps(answer.data)
        assert not answer.is_error and "[REDACTED]" in said and record in said, answer.data
        assert "billing-token" not in said and "not-a-real-bearer-value" not in said, said
    assert memory.get_record(tenant, store, record)["content"] == leaky  # only the answer is masked
