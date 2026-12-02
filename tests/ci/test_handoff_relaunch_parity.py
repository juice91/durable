"""The worker's relaunch of a lost hand-off enqueues exactly what the API's launcher enqueues.

`eap_worker.run_handoff` cannot import `eap_api` (import-linter), so it repeats the workflow names, queues and argument
order of `eap_api.launcher.DBOSRunLauncher`. This runs every launcher method and the worker's builder on the same run and
fails when the DBOS workflow name, queue, partition key, workflow id, application version or arguments differ.
"""

from __future__ import annotations

import json
from uuid import uuid4

from eap_api.launcher import DBOSRunLauncher, LauncherSettings
from eap_api.services.run_options import DRAFT_HANDOFF_VERSION as API_DRAFT_VERSION
from eap_run_store.handoff_relaunch import DRAFT_HANDOFF_VERSION
from eap_worker.run_handoff import enqueue_request

TENANT, VERSION = "t_parity", "v-parity"
TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


class Capture:
    def __init__(self) -> None:
        self.calls: list[tuple[dict, tuple]] = []

    def enqueue(self, options, *args):
        self.calls.append((options, args))


def api_enqueue(call) -> tuple[dict, tuple]:
    capture = Capture()
    launcher = DBOSRunLauncher(LauncherSettings("postgresql://x", "dbos", VERSION), client=capture)
    call(launcher)
    (only,) = capture.calls
    return only


def test_the_draft_version_the_hand_off_carries_is_the_same():
    assert DRAFT_HANDOFF_VERSION == API_DRAFT_VERSION


def test_every_kind_is_enqueued_as_the_api_launcher_does():
    run, agent, kb = uuid4(), uuid4(), uuid4()
    spec = {"name": "a"}
    base = {"run_id": str(run), "tenant_id": TENANT, "traceparent": TRACEPARENT, "input": '{"x":1}'}
    cases = {
        "agent": (
            {**base, "kind": "agent", "agent_id": str(agent), "version": 3, "spec_json": json.dumps(spec)},
            lambda ln: ln.launch(
                run_id=run, tenant_id=TENANT, agent_id=agent, version=3, spec_json=json.dumps(spec),
                input_text='{"x":1}', traceparent=TRACEPARENT,
            ),
        ),
        "draft agent": (
            {**base, "kind": "agent", "agent_id": str(agent), "version": DRAFT_HANDOFF_VERSION,
             "spec_json": json.dumps(spec)},
            lambda ln: ln.launch(
                run_id=run, tenant_id=TENANT, agent_id=agent, version=API_DRAFT_VERSION, spec_json=json.dumps(spec),
                input_text='{"x":1}', traceparent=TRACEPARENT,
            ),
        ),
        "workflow": (
            {**base, "kind": "workflow", "workflow_version_id": "wv-1"},
            lambda ln: ln.launch_workflow(
                run_id=run, tenant_id=TENANT, workflow_version_id="wv-1", input_json='{"x":1}', traceparent=TRACEPARENT
            ),
        ),
        "tool": (
            {**base, "kind": "tool", "tool_id": "clock.now"},
            lambda ln: ln.launch_tool(
                run_id=run, tenant_id=TENANT, tool_id="clock.now", input_json='{"x":1}', traceparent=TRACEPARENT
            ),
        ),
        "eval": (
            {**base, "kind": "eval"},
            lambda ln: ln.launch_eval(run_id=run, tenant_id=TENANT, input_json='{"x":1}', traceparent=TRACEPARENT),
        ),
        "kb_ingest": (
            {**base, "kind": "kb_ingest", "knowledge_base_id": str(kb)},
            lambda ln: ln.launch_kb_ingest(
                run_id=run, tenant_id=TENANT, knowledge_base_id=str(kb), input_json='{"x":1}', traceparent=TRACEPARENT
            ),
        ),
    }
    for name, (handoff, call) in cases.items():
        assert enqueue_request(handoff, VERSION) == api_enqueue(call), name
        without_trace = {**handoff, "traceparent": None}
        assert enqueue_request(without_trace, VERSION)[0].get("attributes") is None, name
