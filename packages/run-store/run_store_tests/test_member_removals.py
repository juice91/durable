"""The record of admins the platform has just taken away (it covers the identity provider's lagging search)."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from eap_run_store.member_removals import WINDOW_SECONDS, MemberAdminRemovals

PG_URL = os.environ.get("EAP_TEST_DATABASE_URL") or ""
pytestmark = pytest.mark.skipif(not PG_URL.startswith("postgresql"), reason="needs Postgres")


@pytest.fixture
def engine():
    made = create_engine(PG_URL)
    yield made
    made.dispose()


def tenant() -> str:
    return f"t-{uuid.uuid4().hex}"


def age(engine, tenant_id: str, seconds: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE member_admin_removals SET recorded_at = now() - make_interval(secs => :s) WHERE tenant_id = :t"),
            {"s": seconds, "t": tenant_id},
        )


def rows(engine, tenant_id: str) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT count(*) FROM member_admin_removals WHERE tenant_id = :t"), {"t": tenant_id}
        ).scalar_one()


def test_recorded_removals_are_seen_by_another_store_and_only_in_their_tenant(engine):
    mine, other = tenant(), tenant()
    assert MemberAdminRemovals(engine).record(mine, "u-1") is True
    reader = MemberAdminRemovals(engine)
    assert reader.recent(mine) == {"u-1"}
    assert reader.recent(other) == frozenset()
    reader.discard(other, "u-1")
    assert reader.recent(mine) == {"u-1"}
    reader.discard(mine, "u-1")
    assert reader.recent(mine) == frozenset()


def test_recording_again_says_so_and_restarts_the_window(engine):
    store, mine = MemberAdminRemovals(engine), tenant()
    store.record(mine, "u-1")
    age(engine, mine, WINDOW_SECONDS - 5)
    assert store.record(mine, "u-1") is False
    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT now() - recorded_at < interval '1 minute' FROM member_admin_removals WHERE tenant_id = :t"),
            {"t": mine},
        ).scalar_one()


def test_an_expired_removal_no_longer_counts_and_is_deleted(engine):
    store, mine = MemberAdminRemovals(engine), tenant()
    store.record(mine, "u-1")
    age(engine, mine, WINDOW_SECONDS + 1)
    assert store.recent(mine) == frozenset()
    assert store.record(mine, "u-2") is True
    assert rows(engine, mine) == 1
    age(engine, mine, WINDOW_SECONDS + 1)
    assert store.record(mine, "u-2") is True  # an expired entry is new again


def test_the_window_is_far_longer_than_the_measured_lag():
    assert WINDOW_SECONDS >= 600  # ZITADEL's search was measured up to about 60 s behind
