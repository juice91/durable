"""`POST /ag-ui/agents/{id}/threads/{threadId}/messages`: messages added to a thread without running the agent."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import text

from eap_api.ag_ui.input import derive_agent_run_id, derive_conversation_id
from eap_run_store import EventLog, RunStore

from .conftest import get_auth_header
from .iam_model_engine import AllowAll
from .run_helpers import requires_pg
from .test_agui6_agent_endpoints import (  # noqa: F401 - fixtures
    _key,
    ag,
    agui_settings,
    body,
    complete,
    post,
    tenant,
    user,
    worker,
)
from .test_runs import make_agent

pytestmark = requires_pg

VOICE = [
    {"id": "v1", "role": "user", "content": "[voice] what is the time?"},
    {"id": "v2", "role": "assistant", "content": "It is noon."},
]


def append(client, agent_id: str, headers, *messages, thread: str = "t", append_id: str = "a1", **extra: Any):
    payload = {"appendId": append_id, "source": "voice", "messages": list(messages or VOICE), **extra}
    return client.post(f"/api/v1/ag-ui/agents/{agent_id}/threads/{thread}/messages", json=payload, headers=headers)


def thread_of(client, agent_id: str, headers, thread: str = "t") -> dict[str, Any]:
    r = client.get(f"/api/v1/ag-ui/agents/{agent_id}/threads/{thread}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def rows(app, tenant_id: str) -> list[dict[str, Any]]:
    with app.state.database_engine.connect() as conn:
        return [dict(r) for r in conn.execute(
            text(
                "SELECT id, status, turn, input, output, messages, appended, principal, conversation_id, model_id,"
                " input_tokens, cost_usd FROM runs WHERE tenant_id = :t ORDER BY created_at, turn"
            ),
            {"t": tenant_id},
        ).mappings()]


def world(ag, tenant_id: str):
    client, app = ag
    h = get_auth_header(tenant_id, "alice")
    return client, app, h, make_agent(client, h)


def error_type(response) -> str:
    return response.json()["detail"][0]["type"]


def test_append_stores_a_completed_turn_and_runs_nothing(ag, tenant, worker):
    client, app, h, agent_id = world(ag, tenant)
    assert post(client, agent_id, body("t", "r1", user("u1", "hello")), h)[0] == 200
    worker.calls.clear()
    r = append(client, agent_id, h)
    assert r.status_code == 201, r.text
    assert r.json() == {"appendId": "a1", "messages": 2}
    assert worker.calls == []  # nothing handed to the worker
    turn = rows(app, tenant)[-1]
    assert (turn["turn"], turn["status"], turn["principal"]) == (2, "completed", "user:alice")
    assert (turn["input"], turn["output"]) == ("[voice] what is the time?", "It is noon.")
    assert turn["model_id"] is None and turn["input_tokens"] is None and turn["cost_usd"] is None
    assert EventLog(app.state.database_engine).list_events(tenant, uuid.UUID(turn["id"])) == []

    view = thread_of(client, agent_id, h)
    assert view["messages"][2:] == [{**VOICE[0], "source": "voice"}, {**VOICE[1], "source": "voice"}]
    assert [run["turn"] for run in view["runs"]] == [1]  # appended messages are not a run
    assert view["activeRunId"] is None


def test_any_role_order_and_every_message_is_kept_and_the_next_snapshot_has_them(ag, tenant):
    client, _, h, agent_id = world(ag, tenant)
    messages = [
        {"id": "m1", "role": "assistant", "content": "Hello."},
        {"id": "m2", "role": "user", "content": "one"},
        {"id": "m3", "role": "user", "content": "two"},
    ]
    assert append(client, agent_id, h, *messages).status_code == 201  # a thread before its first run
    view = thread_of(client, agent_id, h)
    assert view["messages"] == [{**m, "source": "voice"} for m in messages] and view["runs"] == []

    # A client that re-sends its whole history runs only what is new: the appended user messages are not run again.
    status, detail, frames = post(client, agent_id, body("t", "r1", *messages, user("u9", "typed")), h)
    assert status == 200, detail
    conversation = frames[1].data["value"]["conversation_id"]
    turns = RunStore(ag[1].state.database_engine).list_turns(tenant, conversation)
    assert [t["input"] for t in turns] == ["one\n\ntwo", "typed"]
    status, _, frames = post(client, agent_id, body("t", "r1", *messages, user("u9", "typed")), h)
    snapshot = next(f.data["messages"] for f in frames if f.data and f.data["type"] == "MESSAGES_SNAPSHOT")
    assert snapshot == [*({**m, "source": "voice"} for m in messages), {"id": "u9", "role": "user", "content": "typed"}]

    # Nothing but appended messages is no new input.
    status, detail, _ = post(client, agent_id, body("t", "r2", *messages), h)
    assert status == 422 and detail["detail"][0]["type"] == "no_new_input"


def test_idempotent_on_append_id(ag, tenant):
    client, app, h, agent_id = world(ag, tenant)
    assert append(client, agent_id, h).status_code == 201
    again = append(client, agent_id, h)
    assert again.status_code == 200 and again.json() == {"appendId": "a1", "messages": 2}
    other = append(client, agent_id, h, {"id": "v1", "role": "user", "content": "something else"})
    assert other.status_code == 409 and error_type(other) == "append_id_conflict"
    assert len(rows(app, tenant)) == 1
    assert append(client, agent_id, h, append_id="a2").status_code == 201
    assert append(client, agent_id, h, thread="u").status_code == 201  # the key is per thread
    assert [r["turn"] for r in rows(app, tenant)] == [1, 2, 1]


def test_409_with_retry_after_while_the_latest_turn_runs(ag, tenant, worker):
    client, app, h, agent_id = world(ag, tenant)
    assert append(client, agent_id, h).status_code == 201
    worker.hold = True
    with client.stream("POST", f"/api/v1/ag-ui/agents/{agent_id}", json=body("t", "r1", user("u1", "x")), headers=h) as r:
        assert r.status_code == 200
    busy = append(client, agent_id, h, append_id="a2")
    assert busy.status_code == 409 and error_type(busy) == "turn_in_progress"
    assert busy.headers["Retry-After"] == "5"
    assert len(rows(app, tenant)) == 2
    assert append(client, agent_id, h).status_code == 200  # a retry of a recorded append is still answered
    complete(app, tenant, derive_agent_run_id(tenant, agent_id, "t", "r1"), "done")
    assert append(client, agent_id, h, append_id="a2").status_code == 201


def test_archived_unpublished_unknown_and_foreign_agents(ag, tenant):
    client, app, h, agent_id = world(ag, tenant)
    assert append(client, agent_id, h).status_code == 201
    other_tenant = f"t{uuid.uuid4().hex[:10]}"
    app.state.test_tenants.append(other_tenant)
    foreign = append(client, agent_id, get_auth_header(other_tenant, "bob"))
    assert foreign.status_code == 404 and rows(app, other_tenant) == []
    assert append(client, str(uuid.uuid4()), h).status_code == 404
    draft_only = make_agent(client, h, publish=False)
    refused = append(client, draft_only, h)
    assert refused.status_code == 409 and refused.json() == {"detail": "Agent has no published version"}

    assert client.post(f"/api/v1/agents/{agent_id}/archive", headers=h).status_code == 200
    archived = append(client, agent_id, h, append_id="a2")
    assert archived.status_code == 409 and "archived" in archived.json()["detail"].lower()
    assert append(client, agent_id, h).status_code == 200  # the recorded one is still a retry
    assert len(rows(app, tenant)) == 1


def test_a_thread_another_tenant_has_is_a_thread_of_ones_own(ag, tenant):
    """Thread ids are the tenant's (D3): naming another tenant's conversation never reaches it."""
    client, app, h, agent_id = world(ag, tenant)
    assert append(client, agent_id, h).status_code == 201
    conversation = derive_conversation_id(tenant, agent_id, "t")
    other_tenant = f"t{uuid.uuid4().hex[:10]}"
    app.state.test_tenants.append(other_tenant)
    bob = get_auth_header(other_tenant, "bob")
    bobs_agent = make_agent(client, bob)
    assert append(client, bobs_agent, bob, thread=conversation).status_code == 201
    assert rows(app, other_tenant)[0]["conversation_id"] != conversation
    assert len(rows(app, tenant)) == 1


def test_api_keys_resource_and_allowlist(ag, tenant):
    client, app, h, agent_id = world(ag, tenant)
    _, key = _key(client, tenant, agent_ids=[agent_id])
    headers = {"Authorization": f"Bearer {key}"}
    assert append(client, agent_id, headers, resourceId="person-1").status_code == 201
    conversation = RunStore(app.state.database_engine).get_conversation(
        tenant, derive_conversation_id(tenant, agent_id, "t")
    )
    assert conversation["resource_id"] == "person-1" and conversation["title"] == "[voice] what is the time?"
    mismatch = append(client, agent_id, headers, append_id="a2", resourceId="person-2")
    assert mismatch.status_code == 409 and error_type(mismatch) == "resource_mismatch"
    assert append(client, make_agent(client, h), headers).status_code == 404  # outside the key's allowlist


def test_needs_run_on_the_agent(ag, tenant):
    from dataclasses import replace

    from eap_api.deps import iam_of
    from eap_iam import Decision

    class NoRun(AllowAll):
        async def check(self, principal, action, resource):
            return Decision(allowed=action != "run", reason="test")

        async def check_many(self, principal, action, resources):
            return {str(r.id): await self.check(principal, action, r) for r in resources}

    client, app, _, agent_id = world(ag, tenant)
    _, key = _key(client, tenant)
    app.state.iam = replace(iam_of(app), policy=NoRun())
    refused = append(client, agent_id, {"Authorization": f"Bearer {key}"})
    assert refused.status_code == 403, refused.text
    assert rows(app, tenant) == []


def test_input_limits(ag, tenant):
    client, app, h, agent_id = world(ag, tenant)

    def refused(*messages, **extra):
        return append(client, agent_id, h, *messages, **extra)

    one = {"id": "m", "role": "user", "content": "x"}
    for bad in (
        refused({**one, "role": "system"}),
        refused({**one, "content": "  "}),
        refused({**one, "content": [{"type": "image", "source": {}}]}),
        refused(one, one),
        refused(one, {"id": "t1", "role": "tool", "toolCallId": "c1", "content": "late"}),
        refused({"id": "t1", "role": "tool", "toolCallId": "c1", "content": "only"}),
        refused(*({**one, "id": f"m{i}"} for i in range(101))),
        refused(one, appendId="é"),
        refused(one, source="Voice Call"),
        refused(one, extra=True),
        refused({**one, "name": "x"}),
    ):
        assert bad.status_code == 422, bad.text
    too_large = refused({**one, "content": "x" * (64 * 1024 + 1)})
    assert too_large.status_code == 413
    not_pending = refused({"id": "t1", "role": "tool", "toolCallId": "c1", "content": "r"}, one)
    assert not_pending.status_code == 422 and error_type(not_pending) == "client_tool_result_not_pending"
    assert rows(app, tenant) == []
    with app.state.database_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM conversations WHERE tenant_id = :t"), {"t": tenant}).scalar() == 0
    assert refused({**one, "content": "x" * (64 * 1024)}).status_code == 201


def test_oversize_malformed_and_hostile_requests_record_nothing(ag, tenant):
    client, app, h, agent_id = world(ag, tenant)
    url = f"/api/v1/ag-ui/agents/{agent_id}/threads/t/messages"
    json_headers = {**h, "Content-Type": "application/json"}
    big = b'{"appendId": "a", "pad": "' + b"x" * (2 * 1024 * 1024) + b'"}'
    assert client.post(url, content=big, headers=json_headers).status_code == 413
    for raw in (b"", b"{", b"[]", b"null", b"\xff\xfe\x00", b'{"appendId": "a", "appendId": "b"}'):
        status = client.post(url, content=raw, headers=json_headers).status_code
        assert 400 <= status < 500, (raw, status)
    for thread in ("t" * 300, "a%5Cb", "th%C3%A9"):
        assert append(client, agent_id, h, thread=thread).status_code == 404, thread
    assert rows(app, tenant) == []


def pending_turn(ag, tenant_id: str, agent_id: str, headers, worker) -> str:
    """A turn of thread `t` that ended with the client call `c1` (render_ui); returns its run id."""
    client, app = ag
    worker.hold = True
    with client.stream(
        "POST", f"/api/v1/ag-ui/agents/{agent_id}", json=body("t", "r1", user("u1", "draw")), headers=headers
    ) as r:
        assert r.status_code == 200
    worker.hold = False
    run_id = derive_agent_run_id(tenant_id, agent_id, "t", "r1")
    log, rid = EventLog(app.state.database_engine), uuid.UUID(run_id)
    call = {"tool_call_id": "c1", "tool_name": "render_ui", "args": {}}
    log.append(tenant_id, rid, "tool:c1:call", "tool_call", call)
    log.append(tenant_id, rid, "end", "run_completed", {"output": "", "pending_tool_call_ids": ["c1"]})
    stored = [
        {"kind": "request", "parts": [{"part_kind": "user-prompt", "content": "draw"}]},
        {"kind": "response", "parts": [{"part_kind": "tool-call", "tool_name": "render_ui", "tool_call_id": "c1", "args": {}}]},
    ]
    RunStore(app.state.database_engine).set_status(tenant_id, rid, "completed", output="", messages=stored)
    return run_id


RESULT = {"id": "res-1", "role": "tool", "toolCallId": "c1", "content": '{"status":"rendered"}'}


def test_pending_client_tool_calls_must_be_answered_by_the_append(ag, tenant, worker):
    client, app, h, agent_id = world(ag, tenant)
    run_id = pending_turn(ag, tenant, agent_id, h, worker)

    refused = append(client, agent_id, h)
    assert refused.status_code == 409 and error_type(refused) == "client_tool_pending"
    assert refused.json()["detail"][0]["toolCallIds"] == ["c1"] and "Retry-After" not in refused.headers
    wrong = append(client, agent_id, h, {**RESULT, "toolCallId": "zz"}, *VOICE)
    assert wrong.status_code == 422 and error_type(wrong) == "client_tool_result_not_pending"
    assert len(rows(app, tenant)) == 1

    added = append(client, agent_id, h, RESULT, *VOICE)
    assert added.status_code == 201 and added.json()["messages"] == 3, added.text
    first, voice = rows(app, tenant)
    # The return is stored in the turn that made the call, so a history limit cannot separate them.
    assert first["id"] == run_id and first["messages"][-1]["parts"][0]["part_kind"] == "tool-return"
    assert first["messages"][-1]["parts"][0]["tool_name"] == "render_ui"
    assert [m["parts"][0]["part_kind"] for m in voice["messages"]] == ["user-prompt", "text"]
    view = thread_of(client, agent_id, h)
    assert [(m["role"], m.get("toolCallId")) for m in view["messages"]] == [
        ("user", None), ("assistant", None), ("tool", "c1"), ("user", None), ("assistant", None),
    ]
    assert append(client, agent_id, h, append_id="a2").status_code == 201  # nothing waits any more

    # A client that still holds the result and sends it with its next message: the message runs, the result is dropped.
    status, detail, _ = post(
        client, agent_id, body("t", "r2", {**RESULT, "id": "browser-res"}, user("u2", "thanks")), h
    )
    assert status == 200, detail
    assert rows(app, tenant)[-1]["input"] == "thanks"


def test_a_failed_turn_after_a_pending_call_still_needs_the_result(ag, tenant, worker):
    """The history ends at the latest completed turn: a failed turn after it does not answer the call."""
    client, app, h, agent_id = world(ag, tenant)
    pending_turn(ag, tenant, agent_id, h, worker)
    worker.hold = True
    payload = body("t", "r2", {**RESULT, "id": "browser-res"}, user("u2", "and?"))
    with client.stream("POST", f"/api/v1/ag-ui/agents/{agent_id}", json=payload, headers=h) as r:
        assert r.status_code == 200
    failed = uuid.UUID(derive_agent_run_id(tenant, agent_id, "t", "r2"))
    EventLog(app.state.database_engine).append(tenant, failed, "end", "run_failed", {"error": "boom"})
    assert RunStore(app.state.database_engine).set_status(tenant, failed, "failed", error="boom")
    refused = append(client, agent_id, h)
    assert refused.status_code == 409 and error_type(refused) == "client_tool_pending"
    assert append(client, agent_id, h, RESULT, *VOICE).status_code == 201


def test_appended_turns_are_not_listed_or_counted_as_runs(ag, tenant):
    client, app, h, agent_id = world(ag, tenant)
    assert post(client, agent_id, body("t", "r1", user("u1", "hello")), h)[0] == 200
    run_id = derive_agent_run_id(tenant, agent_id, "t", "r1")

    def counted() -> tuple[int, int, int]:
        summary = client.get("/api/v1/metrics/summary", headers=h)
        histogram = client.get("/api/v1/runs/histogram", headers=h)
        breakdown = client.get("/api/v1/metrics/breakdown?by=agent", headers=h)
        assert (summary.status_code, histogram.status_code, breakdown.status_code) == (200, 200, 200), summary.text
        return (
            summary.json()["current"]["runs"],
            sum(b["runs"] for b in histogram.json()["buckets"]),
            sum(i["runs"] for i in breakdown.json()["items"]),
        )

    before = counted()
    assert before == (1, 1, 1)
    assert append(client, agent_id, h).status_code == 201

    listed = client.get("/api/v1/runs", headers=h).json()["items"]
    assert [r["run_id"] for r in listed] == [run_id]
    for query in (f"agent_id={agent_id}", "status=completed", "kind=agent", "q=noon"):
        found = client.get(f"/api/v1/runs?{query}", headers=h).json()["items"]
        assert all(r["run_id"] == run_id for r in found), query
    assert counted() == before

    conversation = derive_conversation_id(tenant, agent_id, "t")
    detail = client.get(f"/api/v1/conversations/{conversation}", headers=h).json()
    assert detail["turn_count"] == 2 and detail["last_turn_status"] == "completed"
    assert "appended" not in detail["runs"][0]
    assert detail["runs"][1]["appended"] == {"source": "voice", "messages": VOICE}


def test_clone_copies_and_delete_scrubs_appended_messages(ag, tenant):
    client, app, h, agent_id = world(ag, tenant)
    assert append(client, agent_id, h).status_code == 201
    conversation = derive_conversation_id(tenant, agent_id, "t")
    cloned = client.post(f"/api/v1/conversations/{conversation}/clone", headers=h)
    assert cloned.status_code == 201, cloned.text
    copy = thread_of(client, agent_id, h, thread=cloned.json()["id"])
    assert [m["id"] for m in copy["messages"]] == ["v1", "v2"] and copy["runs"] == []
    assert client.get("/api/v1/runs", headers=h).json()["items"] == []

    assert client.delete(f"/api/v1/conversations/{conversation}", headers=h).status_code == 204
    gone = next(r for r in rows(app, tenant) if r["conversation_id"] is None)
    assert (gone["input"], gone["output"], gone["messages"]) == (None, None, None)
    assert gone["appended"] is not None  # still marked, so it never turns into a listed run
    assert client.get("/api/v1/runs", headers=h).json()["items"] == []
    late = append(client, agent_id, h)  # the same appendId must not bring the deleted text back
    assert late.status_code == 409 and error_type(late) == "append_id_conflict"
