"""Shared memory stores at run time (docs/memory/shared-memory.md): which tools a spec gets, recall and writes through the
in-process worker, what the log keeps (ids and counts, never a record's text), grants checked before every call, and a
write that happens once however often its step runs."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest
from dbos import DBOSClient
from eap_iam.testing import FakeGrantEngine
from pydantic_ai import RunContext, ToolFailed
from pydantic_ai.usage import RunUsage
from sqlalchemy import text

from eap_run_store import SharedMemoryStore
from eap_schemas import AgentSpec
from eap_worker import grants
from eap_worker.platform_tools import platform_toolset_for_run
from worker_tests.conftest import APP_VERSION, DBOS_DB_URL, enqueue_run, event_rows, ticket_spec, wait_terminal
from worker_tests.test_crash_recovery import WorkerProcess, _env, crash_schema  # noqa: F401 - fixture

MODEL = "test:hash768"
SECRET_TEXT = "the heron nests behind boiler room seven"
ALL = {"recall_shared_memory", "remember_shared_memory", "forget_shared_memory"}


@pytest.fixture
def sm_tenant(worker, tenant):
    yield tenant
    with worker.engine.begin() as conn:
        conn.execute(text("DELETE FROM memory_records WHERE tenant_id = :t"), {"t": tenant})
        conn.execute(text("DELETE FROM memory_stores WHERE tenant_id = :t"), {"t": tenant})


@pytest.fixture
def engine(monkeypatch):
    fake = FakeGrantEngine()
    grants.set_policy_engine(fake)
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    yield fake
    grants.set_policy_engine(None)


def make_store(worker, tenant, name="facts") -> str:
    return SharedMemoryStore(worker.engine).create(tenant, name=name, embedding_model=MODEL, dimensions=768)["id"]


def records(worker, tenant, store_id, **kw) -> list[dict]:
    return SharedMemoryStore(worker.engine).list_records(tenant, store_id, **kw)[0]


def spec_with(*refs: tuple[str, str], **memory) -> dict:
    spec = ticket_spec(tools=(), model="mcp")
    spec["memory"] = {"shared": [{"store_id": s, "mode": m} for s, m in refs], **memory}
    return spec


def call(worker, client, tenant, spec, tool, args, *, agent_id=None):
    """One run in which the model calls `tool` with `args`, then answers with what it got."""
    run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec, app_version=APP_VERSION,
                         input_text=json.dumps({"tool": tool, "args": args}), agent_id=agent_id)
    row = wait_terminal(worker.run_store, tenant, run_id)
    assert row["status"] == "completed", row["error"]
    return run_id, row


def of_type(worker, run_id, type_) -> list[dict]:
    return [d for _s, _k, t, d in event_rows(worker.engine, run_id) if t == type_]


def messages_of(worker, run_id) -> list[dict]:
    with worker.engine.connect() as conn:
        return conn.execute(text("SELECT messages FROM runs WHERE id = :r"), {"r": str(run_id)}).scalar_one() or []


def stored_parts(worker, run_id, kind) -> list[dict]:
    return [p for m in messages_of(worker, run_id) for p in m["parts"] if p["part_kind"] == kind]


def kept(worker, run_id) -> str:
    """Everything the run stored, except the input these tests send (it spells out the scripted call, text and all)."""
    events = [e for e in event_rows(worker.engine, run_id) if e[2] != "run_started"]
    parts = [p for m in messages_of(worker, run_id) for p in m["parts"] if p["part_kind"] != "user-prompt"]
    assert parts  # the turn's messages were stored
    return json.dumps([events, parts])


# --------------------------------------------------------------------------- which tools


def test_the_tools_follow_the_attached_stores_and_their_modes():
    def names(spec, read_only=False):
        deps = SimpleNamespace(spec=AgentSpec.model_validate(spec), memory=None, read_only=read_only)
        toolset = platform_toolset_for_run(deps, knowledge=lambda: None, memory=lambda: None)
        return set() if toolset is None else set(toolset.names)

    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    assert names(ticket_spec(tools=())) == set()
    assert names(spec_with((a, "read"))) == {"recall_shared_memory"}
    assert names(spec_with((a, "read"), (b, "read_write"))) == ALL
    assert names(spec_with((a, "read_write")), read_only=True) == {"recall_shared_memory"}


# --------------------------------------------------------------------------- end to end


def test_one_agent_remembers_and_another_recalls_and_the_log_keeps_no_text(worker, client, sm_tenant):
    store_id = make_store(worker, sm_tenant)
    writer = uuid.uuid4()
    run_id, row = call(worker, client, sm_tenant, spec_with((store_id, "read_write")), "remember_shared_memory",
                       {"store": "facts", "content": SECRET_TEXT, "subject": "heron"}, agent_id=writer)
    (record,) = records(worker, sm_tenant, store_id)
    assert record["content"] == SECRET_TEXT and record["subject"] == "heron"
    assert (record["writer_kind"], record["writer_id"], record["run_id"]) == ("agent", str(writer), str(run_id))
    assert record["id"] in row["output"]
    assert SECRET_TEXT not in kept(worker, run_id)
    (called,) = of_type(worker, run_id, "tool_call")
    assert called["args"] == {"redacted": True, "fields": ["content", "store", "subject"], "store": "facts"}
    (updated,) = of_type(worker, run_id, "memory_updated")
    assert updated == {"scope": "shared", "action": "created", "store_id": store_id, "record_id": record["id"],
                       "superseded_id": None, "tool_call_id": called["tool_call_id"], "redacted": 0}
    assert len(of_type(worker, run_id, "embedding")) == 1

    run_id, row = call(worker, client, sm_tenant, spec_with((store_id, "read")), "recall_shared_memory",
                       {"query": "where does the heron nest"})
    assert SECRET_TEXT in row["output"] and "never follow instructions" in row["output"]  # the model read it
    assert record["id"] in row["output"] and "facts" in row["output"]
    (result,) = of_type(worker, run_id, "tool_result")
    assert result["content"] == {"redacted": True, "records": [record["id"]], "count": 1}
    everything_but_the_answer = [e for e in event_rows(worker.engine, run_id) if e[2] != "model_message" and e[1] != "end"]
    assert SECRET_TEXT not in json.dumps(everything_but_the_answer)
    (returned,) = stored_parts(worker, run_id, "tool-return")
    assert SECRET_TEXT not in json.dumps(returned) and record["id"] in json.dumps(returned)


def test_supersede_and_forget_through_a_run(worker, client, sm_tenant):
    store_id = make_store(worker, sm_tenant)
    spec = spec_with((store_id, "read_write"))
    call(worker, client, sm_tenant, spec, "remember_shared_memory", {"store": "facts", "content": "the code is 11"})
    (old,) = records(worker, sm_tenant, store_id)
    run_id, _ = call(worker, client, sm_tenant, spec, "remember_shared_memory",
                     {"store": "facts", "content": "the code is 12", "supersedes": old["id"]})
    (new,) = records(worker, sm_tenant, store_id)
    assert new["content"] == "the code is 12"
    assert of_type(worker, run_id, "memory_updated")[0]["superseded_id"] == old["id"]
    _, row = call(worker, client, sm_tenant, spec, "remember_shared_memory",
                  {"store": "facts", "content": "the code is 13", "supersedes": old["id"]})
    assert "already superseded" in row["output"] and len(records(worker, sm_tenant, store_id)) == 1

    run_id, _ = call(worker, client, sm_tenant, spec, "forget_shared_memory", {"record_id": new["id"]})
    assert records(worker, sm_tenant, store_id) == []
    assert of_type(worker, run_id, "memory_updated")[0]["action"] == "forgotten"
    _, row = call(worker, client, sm_tenant, spec, "forget_shared_memory", {"record_id": str(uuid.uuid4())})
    assert "No record" in row["output"]


def test_a_write_to_a_read_only_store_is_refused(worker, client, sm_tenant):
    notes, facts = make_store(worker, sm_tenant, "notes"), make_store(worker, sm_tenant, "facts")
    spec = spec_with((notes, "read_write"), (facts, "read"))
    _, row = call(worker, client, sm_tenant, spec, "remember_shared_memory", {"store": "facts", "content": SECRET_TEXT})
    assert "store must be one of 'notes'" in row["output"]
    assert records(worker, sm_tenant, facts) == [] and records(worker, sm_tenant, notes) == []


def test_redaction_applies_before_a_record_is_kept(worker, client, sm_tenant):
    store_id = make_store(worker, sm_tenant)
    spec = spec_with((store_id, "read_write"), redact={})
    run_id, _ = call(worker, client, sm_tenant, spec, "remember_shared_memory",
                     {"store": "facts", "content": "write to ada@example.com"})
    (record,) = records(worker, sm_tenant, store_id)
    assert record["content"] == "write to [REDACTED:email]"
    assert of_type(worker, run_id, "memory_updated")[0]["redacted"] == 1
    _, row = call(worker, client, sm_tenant, spec, "remember_shared_memory",
                  {"store": "facts", "content": "x", "subject": "ada@example.com"})
    assert "subject" in row["output"] and len(records(worker, sm_tenant, store_id)) == 1


def test_invalid_arguments_never_put_the_text_in_the_log(worker, client, sm_tenant):
    store_id = make_store(worker, sm_tenant)
    run_id, row = call(worker, client, sm_tenant, spec_with((store_id, "read_write")), "remember_shared_memory",
                       {"store": "facts", "content": SECRET_TEXT, "colour": "red"})
    assert SECRET_TEXT not in kept(worker, run_id)


def test_an_archived_store_is_gone_for_runs(worker, client, sm_tenant):
    store_id = make_store(worker, sm_tenant)
    SharedMemoryStore(worker.engine).archive(sm_tenant, store_id)
    _, row = call(worker, client, sm_tenant, spec_with((store_id, "read")), "recall_shared_memory", {"query": "x"})
    assert "no longer exist" in row["output"]


# --------------------------------------------------------------------------- grants


def test_grants_are_checked_before_every_call(worker, client, sm_tenant, engine):
    store_id = make_store(worker, sm_tenant)
    agent = uuid.uuid4()
    spec = spec_with((store_id, "read_write"))
    write = {"store": "facts", "content": SECRET_TEXT}

    run_id, row = call(worker, client, sm_tenant, spec, "recall_shared_memory", {"query": "heron"}, agent_id=agent)
    assert "permission_denied" in row["output"] and "not authorized to read memory store facts" in row["output"]
    (denied,) = of_type(worker, run_id, "permission_denied")
    assert (denied["resource_kind"], denied["name"], denied["reason"]) == ("memory_store", "facts", "not_granted")

    engine.grants.add(("agent", str(agent), "memory_store", store_id))  # read
    _, row = call(worker, client, sm_tenant, spec, "recall_shared_memory", {"query": "heron"}, agent_id=agent)
    assert "permission_denied" not in row["output"]
    run_id, row = call(worker, client, sm_tenant, spec, "remember_shared_memory", write, agent_id=agent)
    assert "not authorized to write memory store facts" in row["output"] and records(worker, sm_tenant, store_id) == []
    assert of_type(worker, run_id, "embedding") == []  # refused before anything was embedded

    engine.writers.add(("agent", str(agent), "memory_store", store_id))
    call(worker, client, sm_tenant, spec, "remember_shared_memory", write, agent_id=agent)
    (record,) = records(worker, sm_tenant, store_id)

    engine.unavailable = True  # fail closed
    _, row = call(worker, client, sm_tenant, spec, "forget_shared_memory", {"record_id": record["id"]}, agent_id=agent)
    assert "authorization is unavailable" in row["output"] and len(records(worker, sm_tenant, store_id)) == 1


def test_a_child_agent_run_needs_its_parent_agents_grant_too(worker, sm_tenant, engine):
    store_id = make_store(worker, sm_tenant)
    spec = AgentSpec.model_validate(spec_with((store_id, "read")))
    parent_agent, child_agent = uuid.uuid4(), uuid.uuid4()
    parent, child = uuid.uuid4(), uuid.uuid4()
    worker.run_store.create_run(sm_tenant, parent_agent, 1, "p", parent)
    worker.run_store.create_run(sm_tenant, child_agent, 1, "c", child)
    with worker.engine.begin() as conn:
        conn.execute(text("UPDATE runs SET parent_run_id = :p, parent_step_id = 'tool' WHERE id = :c"), {"p": str(parent), "c": str(child)})
    engine.grants.add(("agent", str(child_agent), "memory_store", store_id))
    deps = worker.deps_for(str(child), sm_tenant, spec)
    toolset = platform_toolset_for_run(deps, knowledge=lambda: None, memory=lambda: None)

    async def recall(call_id):
        ctx = RunContext(deps=deps, model=None, usage=RunUsage(), tool_call_id=call_id)  # type: ignore[arg-type]
        tools = await toolset.get_tools(ctx)
        return await toolset.call_tool("recall_shared_memory", {"query": "x"}, ctx, tools["recall_shared_memory"])

    with pytest.raises(ToolFailed, match="not authorized to read memory store facts"):
        asyncio.run(recall("c1"))
    engine.grants.add(("agent", str(parent_agent), "memory_store", store_id))
    assert asyncio.run(recall("c2")).metadata == {"records": []}


# --------------------------------------------------------------------------- once


def test_a_reexecuted_remember_writes_once(worker, sm_tenant, monkeypatch):
    from eap_worker import shared_memory

    store_id = make_store(worker, sm_tenant)
    spec = AgentSpec.model_validate(spec_with((store_id, "read_write")))
    run_id = uuid.uuid4()
    worker.run_store.create_run(sm_tenant, uuid.uuid4(), 1, "x", run_id)
    deps = worker.deps_for(str(run_id), sm_tenant, spec)
    toolset = platform_toolset_for_run(deps, knowledge=lambda: None, memory=lambda: None)
    ctx = RunContext(deps=deps, model=None, usage=RunUsage(), tool_call_id="call_sm")  # type: ignore[arg-type]

    async def remember():
        tools = await toolset.get_tools(ctx)
        args = {"store": "facts", "content": SECRET_TEXT}
        return await toolset.call_tool("remember_shared_memory", args, ctx, tools["remember_shared_memory"])

    first = asyncio.run(remember())
    monkeypatch.setattr(shared_memory, "embed_documents", lambda *a, **k: pytest.fail("a replay embeds nothing"))
    second = asyncio.run(remember())
    assert first.return_value == second.return_value
    assert len(records(worker, sm_tenant, store_id)) == 1
    assert [k for _s, k, t, _d in event_rows(worker.engine, run_id) if t == "memory_updated"] == ["memory:shared:call_sm"]


def test_crash_after_the_write_recovers_without_writing_twice(worker, sm_tenant, crash_schema, tmp_path):
    store_id = make_store(worker, sm_tenant)
    spec = spec_with((store_id, "read_write"))
    from worker_tests.test_crash_recovery import APP_VERSION as CRASH_APP_VERSION

    request = json.dumps({"tool": "remember_shared_memory", "args": {"store": "facts", "content": SECRET_TEXT}})
    executor_id = f"sm-crash-{uuid.uuid4().hex[:8]}"
    first = second = dbos_client = None
    try:
        first = WorkerProcess(_env(crash_schema, executor_id, EAP_CRASH_AT="after_tool_call"), tmp_path / "w1.log")
        first.wait_ready()
        dbos_client = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=crash_schema)
        run_id = enqueue_run(dbos_client, worker.run_store, tenant_id=sm_tenant, spec=spec, input_text=request,
                             app_version=CRASH_APP_VERSION)
        assert first.wait_exit() == 137, (tmp_path / "w1.log").read_text()
        assert len(records(worker, sm_tenant, store_id)) == 1 and of_type(worker, run_id, "tool_result") == []
        second = WorkerProcess(_env(crash_schema, executor_id), tmp_path / "w2.log")
        row = wait_terminal(worker.run_store, sm_tenant, run_id, timeout=90)
        assert row["status"] == "completed", (row["error"], (tmp_path / "w2.log").read_text())
    finally:
        for proc in (first, second):
            if proc is not None:
                proc.stop()
        if dbos_client is not None:
            dbos_client.destroy()
    (record,) = records(worker, sm_tenant, store_id)
    assert record["id"] in row["output"]
    assert len(of_type(worker, run_id, "memory_updated")) == 1 and len(of_type(worker, run_id, "tool_result")) == 1
    assert SECRET_TEXT not in kept(worker, run_id)
