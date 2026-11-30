"""RunStore.within: the store on a caller's connection, so recording a run never takes a second one."""

from __future__ import annotations

import os
import uuid

import pytest

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from eap_run_store import RunStore

PG_URL = os.environ.get("EAP_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not PG_URL.startswith("postgresql"), reason="needs Postgres: set EAP_TEST_DATABASE_URL")


def test_inside_the_callers_transaction_it_uses_that_connection_and_commits_with_it():
    engine = create_engine(PG_URL, pool_size=1, max_overflow=0, pool_timeout=2)
    other = create_engine(PG_URL)
    tenant, run_id = f"t_{uuid.uuid4().hex[:10]}", uuid.uuid4()
    store = RunStore(engine)
    try:
        with Session(engine) as db:
            db.execute(text("SELECT 1"))  # the pool's only connection is now the caller's
            bound = store.within(db)
            assert bound.create_run(tenant, uuid.uuid4(), 1, "hi", run_id) == (run_id, True)
            assert bound.get_run(tenant, run_id)["status"] == "queued"
            assert RunStore(other).get_run(tenant, run_id) is None  # not committed yet
            db.commit()
            assert RunStore(other).get_run(tenant, run_id) is not None
            assert bound.get_run(tenant, run_id) is not None  # no transaction: from the pool again
    finally:
        with other.begin() as conn:
            conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": tenant})
        engine.dispose()
        other.dispose()
