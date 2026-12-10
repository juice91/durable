"""`RunStore.append_messages`: one completed turn marked `appended`, tenant-scoped, idempotent, and not a run to any
reader of runs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from eap_run_store import ConversationNotFound, RunIdConflict, RunStore, TurnInProgress
from eap_run_store.appends import (
    AppendedMessage,
    AppendedToolResult,
    AppendIdConflict,
    AppendWrite,
    ClientToolResultNotPending,
)
from eap_run_store.platform_reads import list_recent_runs, list_runs_with_previews
from run_store_tests.test_conversations import other_tenant, store, tenant  # noqa: F401 - fixtures


def write(*messages: tuple[str, str], run_id=None, fingerprint: str = "f1", results=()) -> AppendWrite:
    return AppendWrite(
        run_id=run_id or uuid4(), append_id="a1", source="voice", fingerprint=fingerprint,
        messages=tuple(
            AppendedMessage(f"m{i}", role, content)
            for i, (role, content) in enumerate(messages or (("user", "hi"), ("assistant", "hello")))
        ),
        tool_results=tuple(results),
    )


def test_append_adds_one_completed_turn_and_moves_the_conversation(store: RunStore, tenant):  # noqa: F811
    conv, _ = store.create_conversation(tenant, uuid4())
    new = write(("user", "one"), ("assistant", "two"), ("user", "three"))
    assert store.append_messages(tenant, conv["id"], 3, new) is True

    after = store.get_conversation(tenant, conv["id"])
    assert after["turn_count"] == 1 and after["updated_at"] > conv["updated_at"] and after["title"] == "one three"
    run = store.get_run(tenant, new.run_id)
    assert (run["status"], run["agent_version"]) == ("completed", 3)
    assert (run["input"], run["output"]) == ("one\n\nthree", "two")
    assert run["appended"]["message_ids"] == ["m0", "m1", "m2"] and run["finished_at"] is not None
    (turn,) = store.completed_turns_before(tenant, conv["id"], 2)
    assert [m["kind"] for m in turn["messages"]] == ["request", "response", "request"]
    assert store.appended_inputs(tenant, conv["id"]) == ({"m0", "m2"}, set())


def test_a_retry_adds_nothing_and_another_request_conflicts(store: RunStore, tenant):  # noqa: F811
    conv, _ = store.create_conversation(tenant, uuid4())
    other, _ = store.create_conversation(tenant, uuid4())
    new = write()
    assert store.append_messages(tenant, conv["id"], 1, new) is True
    assert store.append_messages(tenant, conv["id"], 1, new) is False
    with pytest.raises(AppendIdConflict):
        store.append_messages(tenant, conv["id"], 1, write(run_id=new.run_id, fingerprint="f2"))
    with pytest.raises(AppendIdConflict):
        store.append_messages(tenant, other["id"], 1, new)
    assert store.get_conversation(tenant, conv["id"])["turn_count"] == 1


def test_append_is_tenant_scoped(store: RunStore, tenant, other_tenant):  # noqa: F811
    conv, _ = store.create_conversation(tenant, uuid4())
    theirs, _ = store.create_conversation(other_tenant, uuid4())
    with pytest.raises(ConversationNotFound):
        store.append_messages(other_tenant, conv["id"], 1, write())
    new = write()
    store.append_messages(tenant, conv["id"], 1, new)
    with pytest.raises(RunIdConflict):
        store.append_messages(other_tenant, theirs["id"], 1, new)
    assert store.appended_inputs(other_tenant, conv["id"]) == (set(), set())
    assert store.get_conversation(other_tenant, theirs["id"])["turn_count"] == 0


def test_refused_while_a_turn_is_not_terminal_and_results_need_a_pending_call(store: RunStore, tenant):  # noqa: F811
    conv, _ = store.create_conversation(tenant, uuid4())
    with pytest.raises(ClientToolResultNotPending):
        store.append_messages(tenant, conv["id"], 1, write(results=[AppendedToolResult("c1", "x")]))
    store.create_turn(tenant, conv["id"], 1, "typed", uuid4())
    with pytest.raises(TurnInProgress):
        store.append_messages(tenant, conv["id"], 1, write())
    assert store.get_conversation(tenant, conv["id"])["turn_count"] == 1


def test_readers_of_runs_do_not_see_appends(store: RunStore, tenant):  # noqa: F811
    agent_id = uuid4()
    conv, _ = store.create_conversation(tenant, agent_id)
    store.append_messages(tenant, conv["id"], 1, write())
    run_id, _ = store.create_turn(tenant, conv["id"], 1, "typed", uuid4())

    assert [r["id"] for r in store.list_runs(tenant)] == [str(run_id)]
    now = datetime.now(timezone.utc)
    ids, more = store.agent_run_ids(
        tenant, agent_id, start=now - timedelta(hours=1), end=now + timedelta(hours=1), limit=10
    )
    assert (ids, more) == ([str(run_id)], False)
    for read in (list_recent_runs, list_runs_with_previews):
        assert [r["run_id"] for r in read(store.engine, tenant)["items"]] == [str(run_id)], read.__name__


def test_a_clone_keeps_the_marker(store: RunStore, tenant):  # noqa: F811
    conv, _ = store.create_conversation(tenant, uuid4())
    store.append_messages(tenant, conv["id"], 1, write())
    copy = store.clone_conversation(tenant, conv["id"], None)
    (turn,) = store.list_turns(tenant, copy["id"])
    assert turn["appended"]["source"] == "voice"
    assert store.list_runs(tenant) == []
