"""Crash recovery of a live LLM judge: the worker dies inside the judge's model step (the provider
answered, nothing recorded); a fresh process finishes it with one score event, one usage row, one
budget reservation and a gap-free seq. Real subprocesses, always stopped in `finally`."""

from __future__ import annotations

import uuid

from dbos import DBOSClient
from sqlalchemy import text

from eap_run_store import ScorerStore
from worker_tests.conftest import DBOS_DB_URL, enqueue_run, event_rows, wait_for
from worker_tests.test_crash_recovery import APP_VERSION as CRASH_APP_VERSION
from worker_tests.test_crash_recovery import WorkerProcess, _env, crash_schema  # noqa: F401 - fixture
from worker_tests.test_score_llm_judge import SPEC, judge_scorer


def test_a_crash_during_the_judge_step_resumes_with_one_score(worker, tenant, crash_schema, tmp_path):
    store = ScorerStore(worker.engine)
    agent = uuid.uuid4()
    executor_id = f"judge-crash-{uuid.uuid4().hex[:8]}"
    client = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=crash_schema)
    procs: list[WorkerProcess] = []
    try:
        scorer = store.create(tenant, "crash-judge", judge_scorer())
        store.attach(tenant, agent, scorer.id)
        crashing = WorkerProcess(
            _env(crash_schema, executor_id, EAP_CRASH_AT="score_judge_request",
                 EAP_CRASH_MARKER=str(tmp_path / "marker")),
            tmp_path / "worker-crash.log",
        )
        procs.append(crashing)
        crashing.wait_ready()
        run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=SPEC, input_text="pineapple",
                             app_version=CRASH_APP_VERSION, agent_id=agent)
        assert crashing.wait_exit() == 137, (tmp_path / "worker-crash.log").read_text()
        # The run itself was finished before the judge ran.
        assert worker.run_store.get_run(tenant, run_id)["status"] == "completed"
        keys = [e[1] for e in event_rows(worker.engine, run_id)]
        assert f"score:call:{scorer.id}" in keys and f"score:{scorer.id}" not in keys

        recovering = WorkerProcess(_env(crash_schema, executor_id), tmp_path / "worker-recover.log")
        procs.append(recovering)
        wait_for(
            lambda: f"score:{scorer.id}" in [e[1] for e in event_rows(worker.engine, run_id)],
            timeout=90, what="the recovered score",
        )
        assert client.retrieve_workflow(f"score:{run_id}:live").get_result() == {"written": 1}
        events = event_rows(worker.engine, run_id)
        assert [e[1] for e in events].count(f"score:{scorer.id}") == 1
        assert [e[2] for e in events].count("score_judge_requested") == 1
        assert [e[0] for e in events] == list(range(len(events)))
        assert next(e[3] for e in events if e[1] == f"score:{scorer.id}")["passed"] is True
        with worker.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT request_key FROM run_model_requests WHERE run_id = :r ORDER BY 1"), {"r": str(run_id)}
            ).scalars().all()
        assert rows == ["model:0", f"score:judge:{scorer.id}"]
    finally:
        for proc in procs:
            proc.kill()
        client.destroy()
        with worker.engine.begin() as conn:
            conn.execute(text("DELETE FROM scorers WHERE tenant_id = :t"), {"t": tenant})
