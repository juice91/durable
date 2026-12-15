"""An AG-UI turn's context in the worker: the recorded free-form client context reaches the model in
the turn's user prompt (never the instructions), is rebuilt the same on recovery, and stays out of
the stored history, events and logs; a context field it filled renders in the instructions."""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

import pytest
from dbos import DBOSClient
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ToolReturnPart, UserPromptPart
from sqlalchemy import text

from eap_schemas.client_context import CLIENT_CONTEXT_OPEN, client_context_text, render_client_context
from eap_worker.client_context import strip_client_context, with_client_context
from worker_tests.conftest import APP_VERSION, DBOS_DB_URL, enqueue_run, event_rows, ticket_spec, wait_terminal
from eap_schemas.run_options import RunOptions

ENTRIES = [{"description": "cart", "value": "Zq9Cart"}]
BLOCK = render_client_context(client_context_text(ENTRIES))


def spec_of(model: str, **extra: Any) -> dict[str, Any]:
    return {**ticket_spec(tools=(), model=model), "instructions": "Be brief.", **extra}


def turn(worker, client, tenant, conv, input_text: str, spec, *, entries=ENTRIES, **options) -> uuid.UUID:
    """What the AG-UI route does: the numbered turn with its client context, then the hand-off."""
    run_id, created = worker.run_store.create_turn(
        tenant, conv["id"], 1, input_text, uuid.uuid4(), options=RunOptions(client_context=entries, **options)
    )
    assert created
    enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec, input_text=input_text,
                app_version=APP_VERSION, run_id=run_id, agent_id=uuid.UUID(conv["agent_id"]), create_row=False)
    return run_id


def with_messages(worker, run: dict[str, Any]) -> dict[str, Any]:
    with worker.engine.connect() as db:
        messages = db.execute(text("SELECT messages FROM runs WHERE id = :r"), {"r": str(run["id"])}).scalar_one()
    return {**run, "messages": messages}


def finished(worker, tenant, run_id) -> dict[str, Any]:
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    return with_messages(worker, run)


def conversation(worker, tenant) -> dict:
    conv, _ = worker.run_store.create_conversation(tenant, uuid.uuid4(), title="client context")
    return conv


def stored_prompts(run: dict[str, Any]) -> list[Any]:
    messages = ModelMessagesTypeAdapter.validate_python(run["messages"])
    return [p.content for m in messages if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, UserPromptPart)]


# --------------------------------------------------------------------------- unit


def test_the_block_goes_before_the_turns_text_and_before_attachment_parts():
    assert with_client_context("hi", BLOCK) == f"{BLOCK}\n\nhi"
    assert with_client_context(["hi", "file"], BLOCK) == [BLOCK, "hi", "file"]
    assert with_client_context(None, BLOCK) == BLOCK  # a turn of client tool results only
    assert with_client_context("hi", "") == "hi" and with_client_context(None, "") is None


def _dump(*messages) -> list[dict[str, Any]]:
    return ModelMessagesTypeAdapter.dump_python(list(messages), mode="json")


def test_stored_messages_lose_the_block_and_nothing_else():
    ret = ToolReturnPart("t", "ok", tool_call_id="c")
    for prompt, left in ((f"{BLOCK}\n\nhi", "hi"), ([BLOCK, "hi", "file"], ["hi", "file"])):
        stripped = strip_client_context(_dump(ModelRequest(parts=[UserPromptPart(prompt)])), BLOCK)
        assert [p["content"] for p in stripped[0]["parts"]] == [left]
    only = strip_client_context(_dump(ModelRequest(parts=[ret, UserPromptPart(BLOCK)])), BLOCK)
    assert [p["part_kind"] for p in only[0]["parts"]] == ["tool-return"]
    untouched = _dump(ModelRequest(parts=[UserPromptPart(f"quoting {BLOCK}")]))
    assert strip_client_context(untouched, BLOCK) == untouched
    assert strip_client_context(untouched, "") == untouched


# --------------------------------------------------------------------------- the worker


def test_the_model_gets_the_block_in_the_user_prompt_and_history_does_not_keep_it(worker, client, tenant):
    spec = spec_of("echo", accept_client_context=True)
    conv = conversation(worker, tenant)
    first = finished(worker, tenant, turn(worker, client, tenant, conv, "hello", spec))
    assert first["output"] == f"Echo: {BLOCK}\n\nhello"
    assert stored_prompts(first) == ["hello"]
    start = event_rows(worker.engine, first["id"])[0]
    assert start[3]["input"] == "hello"

    history = spec_of("history", accept_client_context=True)
    second = finished(worker, tenant, turn(
        worker, client, tenant, conv, "again", history, entries=[{"description": "cart", "value": "Later"}]
    ))
    # The earlier turn's prompt is its text alone; only this turn's context is in this prompt.
    assert "Zq9Cart" not in second["output"] and "Later" in second["output"]
    assert second["output"].count(CLIENT_CONTEXT_OPEN) == 1
    assert stored_prompts(second) == ["again"]


def test_the_block_is_never_in_the_instructions(worker, client, tenant):
    spec = spec_of("context", accept_client_context=True)
    run = finished(worker, tenant, turn(worker, client, tenant, conversation(worker, tenant), "hi", spec))
    assert run["output"] == "Instructions: Be brief."
    requests = [m for m in run["messages"] if m["kind"] == "request"]
    assert "Zq9Cart" not in json.dumps(requests)


def test_a_spec_that_does_not_accept_client_context_never_sends_it(worker, client, tenant):
    run = finished(worker, tenant, turn(worker, client, tenant, conversation(worker, tenant), "hello", spec_of("echo")))
    assert run["output"] == "Echo: hello"


def test_a_mapped_field_renders_in_the_instructions(worker, client, tenant):
    spec = spec_of(
        "context", instructions="Help on the {{context.page}} page.",
        context_fields=[{"name": "page", "type": "string", "required": True}],
    )
    run_id = turn(worker, client, tenant, conversation(worker, tenant), "hi", spec, entries=None,
                  request_context={"page": "checkout"})
    assert finished(worker, tenant, run_id)["output"] == "Instructions: Help on the checkout page."


def test_client_context_never_reaches_events_stored_messages_or_logs(worker, client, tenant, caplog):
    caplog.set_level(logging.DEBUG, logger="eap_worker")
    caplog.set_level(logging.DEBUG, logger="eap_run_store")
    spec = spec_of("context", accept_client_context=True)  # answers with the instructions only
    entries = [{"description": "Zq9Desc", "value": "Zq9Value"}]
    run = finished(worker, tenant, turn(worker, client, tenant, conversation(worker, tenant), "hi", spec,
                                        entries=entries))
    assert "Zq9" not in json.dumps([e[3] for e in event_rows(worker.engine, run["id"])])
    assert "Zq9" not in json.dumps(run["messages"]) and "Zq9" not in str(run["output"])
    for record in caplog.records:
        assert "Zq9" not in str(record.__dict__), record.name


def test_a_turn_of_client_tool_results_still_gets_the_context(worker, client, tenant):
    from worker_tests.test_client_tools import WEATHER, frontend_spec

    spec = frontend_spec(accept_client_context=True)
    conv = conversation(worker, tenant)
    first = finished(worker, tenant, turn(worker, client, tenant, conv, "weather?", spec, client_tools=[WEATHER]))
    call_id = next(e[3] for e in event_rows(worker.engine, first["id"]) if e[2] == "tool_call")["tool_call_id"]
    second = finished(worker, tenant, turn(
        worker, client, tenant, conv, "", spec, client_tools=[WEATHER],
        client_tool_results=[{"tool_call_id": call_id, "content": "sunny", "error": None}],
    ))
    assert second["output"] == "tool said: sunny"
    # The context was a user part of this request, and is not stored with it.
    assert stored_prompts(second) == []
    assert "Zq9Cart" not in json.dumps(second["messages"])


# --------------------------------------------------------------------------- input processors


MAIL = "zq9.person@example.com"
REDACT = {"type": "pii_redact", "config": {"kinds": ["email"], "action": "redact"}}
BLOCKLIST = {"type": "regex_blocklist", "config": {"patterns": ["forbidden-[0-9]+"], "action": "block"}}
MODERATION = {"type": "moderation", "config": {"model": {"provider": "test", "name": "moderation"}}}


def processed(model: str, *processors: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return spec_of(model, accept_client_context=True, input_processors=list(processors), **extra)


def outcomes(worker, run_id) -> list[tuple[str, str]]:
    return [(key, data["action"]) for _s, key, type_, data in event_rows(worker.engine, run_id)
            if type_ == "processor_result"]


def request_keys(worker, run_id) -> list[str]:
    with worker.engine.connect() as db:
        return list(db.execute(
            text("SELECT request_key FROM run_model_requests WHERE run_id = :r ORDER BY request_key"),
            {"r": str(run_id)},
        ).scalars())


def failed(worker, tenant, run_id) -> dict[str, Any]:
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "failed", run
    return with_messages(worker, run)


def test_a_redacting_processor_sees_the_page_context_and_the_model_gets_its_output(worker, client, tenant, caplog):
    caplog.set_level(logging.DEBUG, logger="eap_worker")
    entries = [{"description": "owner", "value": MAIL}]
    run = finished(worker, tenant, turn(
        worker, client, tenant, conversation(worker, tenant), "hello", processed("echo", REDACT), entries=entries
    ))
    block = render_client_context("owner: [REDACTED:email]")
    assert run["output"] == f"Echo: {block}\n\nhello"
    assert outcomes(worker, run["id"]) == [("processor:input:0", "allow"), ("processor:input:0:context", "redact")]
    assert stored_prompts(run) == ["hello"]
    assert "zq9" not in json.dumps([e[3] for e in event_rows(worker.engine, run["id"])])
    assert "zq9" not in json.dumps(run["messages"])
    for record in caplog.records:
        assert "zq9" not in str(record.__dict__), record.name


@pytest.mark.parametrize(
    ("processor", "bad"),
    [pytest.param(BLOCKLIST, "forbidden-7", id="blocklist"), pytest.param(MODERATION, "FLAG_ME", id="moderation")],
)
def test_a_blocked_page_context_fails_the_turn_like_a_blocked_message(worker, client, tenant, processor, bad):
    spec = processed("echo", processor)
    by_message = failed(worker, tenant, turn(
        worker, client, tenant, conversation(worker, tenant), f"say {bad}", spec, entries=None
    ))
    by_context = failed(worker, tenant, turn(
        worker, client, tenant, conversation(worker, tenant), "hello", spec,
        entries=[{"description": "banner", "value": f"zq9 {bad}"}],
    ))
    assert by_context["error"] == by_message["error"] and by_context["output"] is None
    assert not by_context["messages"]
    rows = event_rows(worker.engine, by_context["id"])
    assert [r[1] for r in rows] == ["start", "processor:input:0", "processor:input:0:context", "end"]
    assert rows[-1][3]["error_code"] == event_rows(worker.engine, by_message["id"])[-1][3]["error_code"]
    assert rows[-1][3]["error_code"] == "input_blocked"
    assert outcomes(worker, by_context["id"])[-1] == ("processor:input:0:context", "block")
    assert "zq9" not in json.dumps([r[3] for r in rows])
    # The main model is never called; a moderation check of each text is priced under its own key.
    expected = ["moderation:input:0", "moderation:input:0:context"] if processor is MODERATION else []
    assert request_keys(worker, by_context["id"]) == expected


def test_a_blocked_message_leaves_the_page_context_unprocessed(worker, client, tenant):
    run = failed(worker, tenant, turn(
        worker, client, tenant, conversation(worker, tenant), "forbidden-1", processed("echo", BLOCKLIST)
    ))
    assert [r[1] for r in event_rows(worker.engine, run["id"])] == ["start", "processor:input:0", "end"]


def test_each_text_is_measured_on_its_own(worker, client, tenant):
    spec = processed("echo", {"type": "max_length", "config": {"max_chars": 12, "action": "truncate"}})
    run = finished(worker, tenant, turn(
        worker, client, tenant, conversation(worker, tenant), "hello", spec,
        entries=[{"description": "cart", "value": "a very long page value"}],
    ))
    assert run["output"] == f"Echo: {render_client_context('cart: a very')}\n\nhello"


def test_a_spec_that_does_not_accept_client_context_processes_none(worker, client, tenant):
    spec = spec_of("echo", input_processors=[BLOCKLIST])
    run = finished(worker, tenant, turn(
        worker, client, tenant, conversation(worker, tenant), "hello", spec,
        entries=[{"description": "banner", "value": "forbidden-9"}],
    ))
    assert run["output"] == "Echo: hello"
    assert outcomes(worker, run["id"]) == [("processor:input:0", "allow")]


def test_context_field_values_are_typed_values_that_processors_do_not_read(worker, client, tenant):
    """The same as a native requestContext value: validated by the field, not run through processors."""
    spec = processed("context", REDACT, instructions="Owner: {{context.owner}}",
                     context_fields=[{"name": "owner", "type": "string"}])
    run = finished(worker, tenant, turn(
        worker, client, tenant, conversation(worker, tenant), "hi", spec, entries=None,
        request_context={"owner": MAIL},
    ))
    assert run["output"] == f"Instructions: Owner: {MAIL}"


@pytest.fixture
def crash_schema():
    from worker_tests.conftest import drop_schema, new_schema

    schema = new_schema("eap_test_clientctx_crash")
    yield schema
    drop_schema(schema)


@pytest.mark.parametrize(
    "crash", [
        pytest.param({"EAP_CRASH_AT": "after_event_write", "EAP_CRASH_EVENT_KEY": "start"}, id="after-start-run"),
        pytest.param({"EAP_CRASH_AT": "model_request"}, id="during-model-request"),
        pytest.param(
            {"EAP_CRASH_AT": "after_event_write", "EAP_CRASH_EVENT_KEY": "processor:input:0:context"},
            id="after-context-processors",
        ),
    ],
)
def test_a_recovered_run_gets_the_same_prompt(worker, tenant, crash_schema, tmp_path, crash):
    """Kill the worker after eap.start_run is recorded, rewrite the row's context while it is down,
    recover in a fresh process: the model gets what the first attempt recorded."""
    from worker_tests.test_crash_recovery import APP_VERSION as CRASH_APP_VERSION
    from worker_tests.test_crash_recovery import WorkerProcess, _env

    store = worker.run_store
    processing = crash.get("EAP_CRASH_EVENT_KEY", "").endswith(":context")
    spec = processed("echo", REDACT) if processing else spec_of("echo", accept_client_context=True)
    conv = conversation(worker, tenant)
    # With processors, the recorded (redacted) text is what a recovered run must send.
    entries = [{"description": "owner", "value": MAIL}] if processing else ENTRIES
    block = render_client_context("owner: [REDACTED:email]") if processing else BLOCK
    run_id, _ = store.create_turn(tenant, conv["id"], 1, "hi", uuid.uuid4(), options=RunOptions(client_context=entries))
    client = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=crash_schema)
    executor_id = f"ctx-crash-{uuid.uuid4().hex[:8]}"
    procs: list[WorkerProcess] = []
    try:
        crashing = WorkerProcess(_env(crash_schema, executor_id, EAP_CRASH_MARKER=str(tmp_path / "marker"), **crash),
                                 tmp_path / "worker-crash.log")
        procs.append(crashing)
        crashing.wait_ready()
        enqueue_run(client, store, tenant_id=tenant, spec=spec, input_text="hi", app_version=CRASH_APP_VERSION,
                    run_id=run_id, agent_id=uuid.UUID(conv["agent_id"]), create_row=False)
        assert crashing.wait_exit() == 137, (tmp_path / "worker-crash.log").read_text()
        with worker.engine.begin() as db:
            db.execute(text("UPDATE runs SET client_context = CAST(:c AS jsonb) WHERE id = :r"),
                       {"c": json.dumps([{"description": "cart", "value": "EDITED"}]), "r": str(run_id)})

        recovering = WorkerProcess(_env(crash_schema, executor_id), tmp_path / "worker-recover.log")
        procs.append(recovering)
        run = wait_terminal(store, tenant, run_id, timeout=90)
        assert run["status"] == "completed", (run["error"], (tmp_path / "worker-recover.log").read_text())
        assert run["output"] == f"Echo: {block}\n\nhi"
        assert stored_prompts(with_messages(worker, run)) == ["hi"]
        logs = (tmp_path / "worker-crash.log").read_text() + (tmp_path / "worker-recover.log").read_text()
        assert "EDITED" not in logs and "zq9" not in logs
    finally:
        for proc in procs:
            proc.kill()
        client.destroy()
