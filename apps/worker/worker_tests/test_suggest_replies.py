"""`ui.suggest_replies`: the tool behind Studio's quick-reply buttons. The real worker, DBOS and Postgres: the call and
its replies are in the run's events (what Studio renders from after a reload), and an Architect lists the tool without
the operator's EAP_ALLOWED_TOOLS naming it."""

from __future__ import annotations

import json
import uuid
from dataclasses import replace

from eap_schemas.architect_seed import architect_agent_spec
from eap_schemas.tools import SUGGEST_REPLIES_TOOL_ID
from worker_tests.conftest import APP_VERSION, enqueue_run, event_rows, wait_terminal
from worker_tests.test_architect_system_context import builtin_agent

REPLIES = ["發布", "先加一個審核步驟"]


def test_the_call_and_its_replies_are_stored_in_the_runs_events(worker, client, tenant):
    agent = builtin_agent(worker, tenant)
    spec = {**architect_agent_spec("test:approval").model_dump(mode="json"), "memory": None}
    prompt = json.dumps({"tool": "ui__suggest_replies", "args": {"replies": REPLIES}})
    run_id = uuid.uuid4()
    worker.run_store.create_run(tenant, agent, 1, prompt, run_id)
    enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec, input_text=prompt, app_version=APP_VERSION,
                run_id=run_id, agent_id=agent, create_row=False)
    row = wait_terminal(worker.run_store, tenant, run_id)
    assert row["status"] == "completed", row["error"]
    events = event_rows(worker.engine, run_id)
    assert not [e for e in events if e[2] == "tool_approval_waiting"]  # no card: it changes nothing
    results = [e[3] for e in events if e[2] == "tool_result" and e[3].get("tool_name") == "ui__suggest_replies"]
    assert [r.get("status") for r in results] == ["ok"]
    calls = [e[3] for e in events if e[2] == "tool_call" and e[3].get("tool_name") == "ui__suggest_replies"]
    calls += [c for e in events if e[2] == "model_message" for c in e[3].get("tool_calls") or []
              if c.get("tool_name") == "ui__suggest_replies"]
    assert calls and calls[0]["args"] == {"replies": REPLIES}


def test_a_builtin_agent_may_use_it_whatever_the_deployment_allowlist_names(worker):
    runtime = replace(worker.settings, allowed_tools=frozenset({"clock.now"}))
    original, worker.settings = worker.settings, runtime
    worker.__dict__.pop("allowed_tools", None)
    try:
        assert SUGGEST_REPLIES_TOOL_ID in worker.allowed_tools_for(builtin=True)
        assert SUGGEST_REPLIES_TOOL_ID not in worker.allowed_tools_for(builtin=False)  # the operator decides for others
    finally:
        worker.settings = original
        worker.__dict__.pop("allowed_tools", None)
