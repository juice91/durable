"""The startup reconcile's advisory lock: one holder at a time, released with its connection."""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from eap_run_store.seed_lock import seed_reconcile_lock

PG_URL = os.environ.get("EAP_TEST_DATABASE_URL") or ""
pytestmark = pytest.mark.skipif(not PG_URL.startswith("postgresql"), reason="advisory locks require Postgres")


@pytest.fixture
def engines():
    made = [create_engine(PG_URL), create_engine(PG_URL)]
    yield made
    for engine in made:
        engine.dispose()


def test_a_second_holder_waits_and_gives_up_after_its_time(engines):
    first, second = engines
    with seed_reconcile_lock(first):
        with pytest.raises(OperationalError, match="lock timeout"):
            with seed_reconcile_lock(second, wait_seconds=1):
                pytest.fail("two processes hold the lock")
    with seed_reconcile_lock(second, wait_seconds=1):
        pass


def test_a_holder_that_fails_releases_the_lock_and_pools_a_clean_connection(engines):
    first, second = engines
    with pytest.raises(ValueError):
        with seed_reconcile_lock(first):
            raise ValueError("reconcile broke")
    with seed_reconcile_lock(second, wait_seconds=1):
        pass
    with first.connect() as connection:  # the settings were the transaction's only
        assert connection.exec_driver_sql("SHOW lock_timeout").scalar_one() == "0"
