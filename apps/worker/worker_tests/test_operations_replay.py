"""A proposal waiting for a person survives a worker restart (design: "Studio operations as cards", 4.2; the layout
declaration `operations-propose-tool`). The first worker process parks the run on the card and is stopped (SIGTERM, as a
deploy does); a second one recovers it; the person approves; the run reads the result. The platform wrote the card once
(the recorded `eap.operation_assess` step is replayed, not asked again) and made the change once."""

from __future__ import annotations

import sys
import time
import uuid
from pathlib import Path

from dbos import DBOSClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "api"))

from api_tests.conftest import dev_auth_mode  # noqa: E402,F401 - autouse fixture
from api_tests.mcp_control_helpers import secrets_key, world  # noqa: E402,F401 - fixtures

from eap_run_store import OperationProposalStore  # noqa: E402
from worker_tests.conftest import DBOS_DB_URL, enqueue_run, event_rows, wait_for, wait_terminal  # noqa: E402
from worker_tests.test_conversation import step_names  # noqa: E402
from worker_tests.test_crash_recovery import APP_VERSION, WorkerProcess, _env, crash_schema  # noqa: E402,F401 - fixture
from worker_tests.test_operations_gate import ALICE, asked, bot_spec, seam  # noqa: E402,F401 - fixture


def test_a_recorded_run_with_a_pending_proposal_resumes_after_a_worker_restart(seam, worker, crash_schema, tmp_path):
    import json

    executor_id = f"ops-{uuid.uuid4().hex[:8]}"
    first = WorkerProcess(_env(crash_schema, executor_id), tmp_path / "w1.log")
    second = client = None
    try:
        first.wait_ready()
        client = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=crash_schema)
        run_id = uuid.uuid4()
        prompt = json.dumps({"tool": "operations__propose", "args": {
            "operation": "test.touch", "args": {"thing_id": "thing-1"}, "why": "It is needed."}})
        worker.run_store.create_run(seam.tenant, uuid.UUID(seam.agent_id), 1, prompt, run_id, actor=ALICE)
        enqueue_run(client, worker.run_store, tenant_id=seam.tenant, spec=bot_spec(), input_text=prompt,
                    app_version=APP_VERSION, run_id=run_id, agent_id=uuid.UUID(seam.agent_id), create_row=False)

        # 1. The run parks on the card the platform wrote.
        (card,) = wait_for(lambda: asked(worker, run_id), timeout=90, what="the proposal's approval card")
        written = OperationProposalStore(worker.engine).get(seam.tenant, str(run_id), card["tool_call_id"])
        assert written.status == "open" and card["card_hash"] == written.card_hash

        # 2. The worker stops (a deploy); the run has not ended.
        first.stop()
        assert first.proc.returncode is not None
        assert not [k for _s, k, _t, _d in event_rows(worker.engine, run_id) if k == "end"]

        # 3. The person approves while no worker runs: the change is made in the API's request, once.
        with seam.world.rest() as c:
            r = c.post(f"/runs/{run_id}/tool-approvals/{card['tool_call_id']}/approve",
                       json={"card_hash": card["card_hash"]}, headers=seam.headers)
        assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text

        # 4. A second worker recovers the run: the recorded answer is replayed, the decision found, the result read.
        second = WorkerProcess(_env(crash_schema, executor_id), tmp_path / "w2.log")
        second.wait_ready()
        run = wait_terminal(worker.run_store, seam.tenant, run_id, timeout=150)
        assert run["status"] == "completed", (run["error"], (tmp_path / "w2.log").read_text())
        assert run["output"].startswith("Tool operations__propose outcome=success content=") and "succeeded" in run["output"]
        time.sleep(0.6)  # a second look: recovery adds nothing once terminal

        names = step_names(crash_schema, run_id)
        assert names.count("eap.operation_assess") == 1, names
        keys = [k for _s, k, _t, _d in event_rows(worker.engine, run_id)]
        assert keys.count(f"tool:{card['tool_call_id']}:approval:waiting") == 1 and keys.count("end") == 1
        assert OperationProposalStore(worker.engine).get(
            seam.tenant, str(run_id), card["tool_call_id"]).card_hash == card["card_hash"]
        assert seam.world.sql(
            "SELECT count(*) FROM audit_log WHERE tenant_id = :t AND action = 'operation.test.touch'", t=seam.tenant
        )[0][0] == 1
    finally:
        first.kill()
        if second is not None:
            second.stop()
        if client is not None:
            client.destroy()
