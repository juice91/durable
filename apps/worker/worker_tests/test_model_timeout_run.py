"""A hung model request fails the turn with `model_timeout`, once, and the conversation takes the next turn."""

from __future__ import annotations

import dataclasses
import uuid

from worker_tests.conftest import event_rows, ticket_spec, wait_terminal
from worker_tests.test_conversation import start_turn, step_names


def test_a_hung_turn_fails_with_model_timeout_and_the_conversation_goes_on(
    worker, client, worker_settings, tenant, monkeypatch
):
    monkeypatch.setattr(worker, "settings", dataclasses.replace(worker.settings, model_timeout_s=1.0))
    conversation, _ = worker.run_store.create_conversation(tenant, uuid.uuid4())
    hung = start_turn(client, worker.run_store, tenant, conversation["id"], "hello",
                      spec=ticket_spec(tools=(), model="hang"))
    row = wait_terminal(worker.run_store, tenant, hung)
    assert row["status"] == "failed", row
    assert row["error"] == "ModelRequestTimeout: the model did not respond in time"
    end = [e for e in event_rows(worker.engine, hung) if e[1] == "end"][0]
    assert end[3]["error_code"] == "model_timeout"
    steps = step_names(worker_settings.dbos_system_schema, hung)
    assert steps.count("eap-agent__model.request_stream") == 1  # a timeout is not retried

    answered = start_turn(client, worker.run_store, tenant, conversation["id"], "again",
                          spec=ticket_spec(tools=(), model="history"))
    assert wait_terminal(worker.run_store, tenant, answered)["status"] == "completed"
