"""Messages appended to a conversation without a run (`RunStore.append_messages`, the AG-UI append route) are part of
the next turn's history, in order and with their roles, through the real worker."""

from __future__ import annotations

import uuid

from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)

from eap_run_store.appends import AppendedMessage, AppendedToolResult, AppendWrite
from worker_tests.conftest import wait_terminal
from worker_tests.test_client_tools import WEATHER, client_turn, events, frontend_spec, new_conversation
from worker_tests.test_conversation import start_turn


def append(store, tenant: str, conversation_id: str, *messages: tuple[str, str], results=()) -> None:
    write = AppendWrite(
        run_id=uuid.uuid4(), append_id=uuid.uuid4().hex, source="voice", fingerprint=uuid.uuid4().hex,
        messages=tuple(AppendedMessage(f"m{i}", role, content) for i, (role, content) in enumerate(messages)),
        tool_results=tuple(results),
    )
    assert store.append_messages(tenant, conversation_id, 1, write) is True


def stored(store, tenant: str, conversation_id: str, run_id) -> list:
    turns = store.completed_turns_before(tenant, conversation_id, 99)
    row = next(t for t in turns if t["run_id"] == str(run_id))
    return ModelMessagesTypeAdapter.validate_python(row["messages"])


def test_the_next_turn_sees_appended_messages_in_order(worker, client, tenant):
    store = worker.run_store
    conv, _ = store.create_conversation(tenant, uuid.uuid4(), title="voice")
    # Before any run, starting with the assistant; later ones end on a user message nobody answered.
    append(store, tenant, conv["id"], ("assistant", "Hello."), ("user", "voice one"))
    first = start_turn(client, store, tenant, conv["id"], "typed one")
    run = wait_terminal(store, tenant, first)
    assert run["output"] == "Turn 2. You said: voice one | typed one. I answered 1 times before.", run["error"]
    append(store, tenant, conv["id"], ("user", "voice two"), ("assistant", "Sure."), ("user", "voice three"))
    second = start_turn(client, store, tenant, conv["id"], "typed two")
    run = wait_terminal(store, tenant, second)
    assert run["output"] == (
        "Turn 5. You said: voice one | typed one | voice two | voice three | typed two. I answered 3 times before."
    ), run["error"]

    # A turn still stores only its own messages, also when the history ends on an appended user message.
    for run_id, prompt in ((first, "typed one"), (second, "typed two")):
        request, response = stored(store, tenant, conv["id"], run_id)
        assert isinstance(request, ModelRequest) and isinstance(response, ModelResponse)
        assert [p.content for p in request.parts if isinstance(p, UserPromptPart)] == [prompt]


def test_a_pending_client_call_answered_by_an_append_does_not_break_the_next_turn(worker, client, tenant):
    store = worker.run_store
    conv = new_conversation(worker, tenant)
    spec = frontend_spec()
    first = client_turn(worker, client, tenant, conv["id"], "weather?", spec, tools=[WEATHER])
    assert wait_terminal(store, tenant, first)["status"] == "completed"
    (call_id,) = next(d for k, _t, d in events(worker, first) if k == "end")["pending_tool_call_ids"]

    append(
        store, tenant, conv["id"], ("user", "never mind"), ("assistant", "All right."),
        results=[AppendedToolResult(call_id, "sunny")],
    )
    _, response, returned = stored(store, tenant, conv["id"], first)
    assert returned.parts[0].tool_call_id == call_id and isinstance(returned.parts[0], ToolReturnPart)
    assert returned.parts[0].tool_name == WEATHER["name"] and response.parts[-1].tool_call_id == call_id

    second = client_turn(worker, client, tenant, conv["id"], "thanks", spec, tools=[])
    run = wait_terminal(store, tenant, second)
    assert run["status"] == "completed" and run["output"] == "No client tool offered.", run["error"]
    request, answer = stored(store, tenant, conv["id"], second)
    assert [p.content for p in request.parts if isinstance(p, UserPromptPart)] == ["thanks"]
    assert [p.content for p in answer.parts if isinstance(p, TextPart)] == ["No client tool offered."]


def test_a_client_error_reaches_the_history_as_a_retried_return(worker, client, tenant):
    store = worker.run_store
    conv = new_conversation(worker, tenant)
    spec = frontend_spec()
    first = client_turn(worker, client, tenant, conv["id"], "weather?", spec, tools=[WEATHER])
    assert wait_terminal(store, tenant, first)["status"] == "completed"
    (call_id,) = next(d for k, _t, d in events(worker, first) if k == "end")["pending_tool_call_ids"]
    append(
        store, tenant, conv["id"], ("user", "no luck"),
        results=[AppendedToolResult(call_id, error="geolocation denied")],
    )
    returned = stored(store, tenant, conv["id"], first)[-1].parts[0]
    assert (returned.tool_call_id, returned.content, returned.outcome) == (call_id, "geolocation denied", "retried")
    second = client_turn(worker, client, tenant, conv["id"], "ok", spec, tools=[])
    assert wait_terminal(store, tenant, second)["status"] == "completed"
