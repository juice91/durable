"""The platform through a real PgBouncer in transaction mode (deploy/k8s/pgbouncer-start.sh), as deployed: ordinary
queries through the pooler; LISTEN, the DBOS system database and migrations directly.

Run it with `bash scripts/ci/pgbouncer-routing.sh`, which starts a throwaway Postgres and the pooler, migrates, and
sets the variables below. Without them every test here is skipped."""

from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

APP_URL = os.environ.get("EAP_TEST_POOLING_DATABASE_URL", "")  # Postgres itself
DBOS_URL = os.environ.get("EAP_TEST_POOLING_DBOS_URL", "")  # Postgres itself
POOLER = os.environ.get("EAP_TEST_POOLING_POOLER", "")  # host:port of PgBouncer

pytestmark = pytest.mark.skipif(
    not (APP_URL and DBOS_URL and POOLER),
    reason="needs a Postgres and a PgBouncer: bash scripts/ci/pgbouncer-routing.sh",
)


@pytest.fixture(autouse=True)
def routed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_DATABASE_URL", APP_URL)
    monkeypatch.setenv("EAP_DBOS_URL", DBOS_URL)
    monkeypatch.setenv("EAP_DATABASE_POOLER", POOLER)


def _engine():
    from eap_run_store.pools import PoolSettings, app_engine

    return app_engine(APP_URL, "EAP_API_DB", PoolSettings(5, 10, 30.0))


@pytest.fixture
def engines():
    made = [_engine(), _engine()]
    yield made
    for engine in made:
        engine.dispose()


def test_repeated_statements_work_across_server_connections(engines) -> None:
    """Past psycopg's prepare threshold (5), from more clients than one: a server-side prepared statement would be
    missing on the next transaction's server connection."""
    assert engines[0].url.port == int(POOLER.rsplit(":", 1)[1])

    def work(n: int) -> int:
        total = 0
        with engines[n % 2].connect() as conn:
            for i in range(30):
                total += conn.execute(text("SELECT CAST(:v AS int) + 1"), {"v": i}).scalar_one()
                conn.commit()
        return total

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(work, range(16), timeout=60)) == [465] * 16
    with engines[0].connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM pg_prepared_statements")).scalar_one() == 0


def test_a_transaction_setting_stays_in_its_transaction(engines) -> None:
    with engines[0].connect() as conn:
        conn.execute(text("SET LOCAL statement_timeout = 1234"))
        assert conn.execute(text("SHOW statement_timeout")).scalar_one() == "1234ms"
        conn.commit()
        assert conn.execute(text("SHOW statement_timeout")).scalar_one() == "0"


def test_listen_on_the_direct_connection_receives_notifications_sent_through_the_pooler(engines) -> None:
    from eap_api.database import listen_conninfo
    from eap_api.sse import PostgresDeltaSource
    from eap_schemas import RUN_EVENTS_CHANNEL

    run_id = str(uuid.uuid4())

    async def scenario() -> dict:
        source = PostgresDeltaSource(listen_conninfo(APP_URL))
        try:
            async with source.wakeups(run_id) as wake, source(run_id) as deltas:
                await asyncio.wait_for(wake.wait(), 15)  # the listener is connected
                wake.clear()

                def notify() -> None:
                    with engines[0].begin() as conn:
                        send = text("SELECT pg_notify(:c, :p)")
                        conn.execute(send, {"c": RUN_EVENTS_CHANNEL, "p": f'{{"run_id": "{run_id}"}}'})
                        conn.execute(send, {"c": "eap_run_deltas", "p": f'{{"run_id": "{run_id}", "text": "hi"}}'})

                await asyncio.to_thread(notify)
                await asyncio.wait_for(wake.wait(), 15)
                return await asyncio.wait_for(anext(deltas), 15)
        finally:
            source._listener_task.cancel()

    assert asyncio.run(scenario())["text"] == "hi"


def test_the_webhook_start_lock_excludes_another_replica(engines) -> None:
    from eap_run_store import WebhookStore

    first, second = (WebhookStore(e) for e in engines)
    name = str(uuid.uuid4())
    entered = threading.Event()

    def start() -> None:
        with second.serialize_starts(f"{name}"):
            entered.set()

    # Two processes: the in-process lock must not be what excludes the second one.
    import eap_run_store.webhooks as webhooks

    other = threading.Lock()
    original = webhooks._local_lock
    with first.serialize_starts(name):
        webhooks._local_lock = lambda _trigger: other
        try:
            waiter = threading.Thread(target=start, daemon=True)
            waiter.start()
            assert not entered.wait(0.5)
            # The holder's transaction stays on one server connection while others use the pool.
            for _ in range(20):
                with engines[1].begin() as conn:
                    conn.execute(text("SELECT 1"))
            assert not entered.is_set()
        finally:
            webhooks._local_lock = original
    assert entered.wait(30)
    waiter.join(30)


def test_the_member_and_seed_locks(engines) -> None:
    from eap_run_store.member_lock import MemberWriteLock
    from eap_run_store.seed_lock import seed_reconcile_lock

    first, second = (MemberWriteLock(e) for e in engines)
    tenant = f"t-{uuid.uuid4().hex}"
    held = first.try_acquire(tenant)
    assert held is not None and second.try_acquire(tenant) is None
    held.release()
    again = second.try_acquire(tenant)
    assert again is not None
    again.release()
    with seed_reconcile_lock(engines[0]):
        with pytest.raises(Exception, match="lock timeout"):
            with seed_reconcile_lock(engines[1], wait_seconds=1):
                pass
    with seed_reconcile_lock(engines[1], wait_seconds=5):
        pass


def test_a_run_goes_from_the_api_through_dbos_to_a_live_stream(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The API (pooled queries, DBOSClient direct) enqueues a tool run, the worker (pooled queries, DBOS direct)
    executes it, and its stream is woken by LISTEN: the fallback poll is far longer than the test waits."""
    from fastapi.testclient import TestClient

    schema = f"eap_pooling_{uuid.uuid4().hex[:10]}"
    for name, value in {
        "EAP_AUTH_MODE": "dev", "EAP_DBOS_SYSTEM_SCHEMA": schema, "EAP_APP_VERSION": "pooling-test",
        "EAP_EXECUTOR_ID": "pooling-worker", "EAP_ALLOWED_TOOLS": "clock.sleep", "EAP_QUEUE_POLL_SECONDS": "0.2",
        "EAP_SSE_FALLBACK_POLL_S": "600", "EAP_RATE_LIMIT_BACKEND": "shared", "EAP_BLOB_BACKEND": "fs",
        "EAP_BLOB_DIR": str(tmp_path),
        "EAP_MCP_CATALOG_SCHEDULE": "off", "EAP_MCP_RUNTIME_SWEEP_SCHEDULE": "off", "EAP_SCHEDULE_TICK": "off",
    }.items():
        monkeypatch.setenv(name, value)
    from eap_api.app import create_app
    from eap_worker.app import launch, shutdown
    from eap_worker.config import WorkerSettings
    from eap_worker.runtime import get_runtime

    launch(WorkerSettings.from_env())
    try:
        assert get_runtime().engine.url.port == int(POOLER.rsplit(":", 1)[1])
        app = create_app()
        headers = {"Authorization": f"Bearer dev:pooling-{uuid.uuid4().hex[:8]}:tester"}
        with TestClient(app) as client:
            started = client.post("/api/v1/tools/clock.sleep/runs", json={"input": {"seconds": 2}}, headers=headers)
            assert started.status_code == 202, started.text
            run_id = started.json()["run_id"]
            began = time.monotonic()
            done = threading.Event()
            lines: list[str] = []

            def read() -> None:
                with client.stream("GET", f"/api/v1/runs/{run_id}/stream", headers=headers) as response:
                    lines.extend(response.iter_lines())
                done.set()

            threading.Thread(target=read, daemon=True).start()
            assert done.wait(60), "the stream did not end: no LISTEN wake-up reached it"
            assert time.monotonic() - began < 60
            run = client.get(f"/api/v1/runs/{run_id}", headers=headers).json()
            assert run["status"] == "completed", run
            assert any("run_completed" in line for line in lines), lines
    finally:
        shutdown()
