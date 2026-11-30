"""Migration 0048_subscription_source_index: the index on `runs` is built CONCURRENTLY when Alembic owns the
transaction (the migrate Job and the CLI), is safe to run again after an interrupted build, and leaves the revision
where it was when it fails."""

from __future__ import annotations

import uuid
from contextlib import contextmanager

import pytest
from sqlalchemy import Column, Index, MetaData, String, Table, create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema

INDEX = "ix_runs_subscription_source"
BEFORE, REVISION = "0047_run_client_context", "0048_subscription_source_index"
_RUN = text(
    "INSERT INTO runs (id, tenant_id, kind, workflow_id, workflow_version, status, input, created_at, updated_at,"
    " finished_at) VALUES (:i, 't1', 'workflow', 'w1', 1, 'completed', '{}', now(), now(), now())"
)


def _upgrade(revision: str, connection=None) -> None:
    from alembic import command

    from eap_db import alembic_config

    command.upgrade(alembic_config(connection), revision)


def _downgrade(revision: str) -> None:
    from alembic import command

    from eap_db import alembic_config

    command.downgrade(alembic_config(), revision)


@contextmanager
def _statements():
    """Every SQL statement any engine executes (the migration environment makes its own)."""
    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append(" ".join(statement.split()))

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(Engine, "before_cursor_execute", record)


@pytest.fixture
def database(monkeypatch):
    """A schema at 0047 with two runs, and EAP_DATABASE_URL pointing at it: migrations run as the CLI runs them."""
    base = _base_url()
    schema = f"eap_test_0048_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base)
    with admin.begin() as conn:
        create_schema(conn, schema)
    admin.dispose()
    url = schema_url(base, schema)
    monkeypatch.setenv("EAP_DATABASE_URL", url)
    engine = create_engine(url)
    try:
        _upgrade(BEFORE)
        with engine.begin() as conn:
            conn.execute(_RUN, {"i": "r1"})
            conn.execute(_RUN, {"i": "r2"})
        yield engine
    finally:
        engine.dispose()
        drop_schema(base, schema)


def _revision(engine) -> str:
    with engine.connect() as conn:
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _index(engine) -> tuple[bool, bool, str] | None:
    """(valid, unique, definition) of the index in this schema, or None."""
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT i.indisvalid, i.indisunique, pg_get_indexdef(i.indexrelid) FROM pg_index i"
                " JOIN pg_class c ON c.oid = i.indexrelid"
                " WHERE c.relname = :n AND c.relnamespace = current_schema()::regnamespace"
            ),
            {"n": INDEX},
        ).first()
    return None if row is None else tuple(row)


@requires_schema
def test_the_index_is_built_concurrently_and_dropped_concurrently(database):
    with _statements() as seen:
        _upgrade(REVISION)
    assert any(s.startswith(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX}") for s in seen), seen
    valid, unique, definition = _index(database)
    assert valid and not unique and "(tenant_id, workflow_id, finished_at)" in definition and "WHERE" in definition
    assert _revision(database) == REVISION
    with _statements() as seen:
        _downgrade(BEFORE)
    assert f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}" in seen
    assert _index(database) is None and _revision(database) == BEFORE


@requires_schema
def test_an_invalid_index_left_by_an_interrupted_build_is_rebuilt(database):
    """A concurrent build that fails leaves an invalid index of the same name: IF NOT EXISTS alone would keep it."""
    with pytest.raises(IntegrityError):  # duplicates make a concurrent unique build fail, as an interrupt would
        with database.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            runs = Table("runs", MetaData(), Column("tenant_id", String))
            Index(INDEX, runs.c.tenant_id, unique=True, postgresql_concurrently=True).create(conn)
    assert _index(database)[0] is False
    _upgrade(REVISION)
    valid, unique, definition = _index(database)
    assert valid and not unique and "finished_at" in definition


@requires_schema
def test_a_build_that_finished_before_the_revision_was_written_is_kept(database):
    _upgrade(REVISION)
    with database.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        before = conn.execute(text("SELECT to_regclass(:n)::oid"), {"n": INDEX}).scalar_one()
    _upgrade("head")
    with database.connect() as conn:
        assert conn.execute(text("SELECT to_regclass(:n)::oid"), {"n": INDEX}).scalar_one() == before


@requires_schema
def test_a_build_that_cannot_finish_leaves_the_revision_and_a_retry_completes(database, monkeypatch):
    """What the deploy judges a failed migration by: the revision is unchanged, so the previous release is put back."""
    monkeypatch.setenv("EAP_MIGRATE_INDEX_LOCK_TIMEOUT", "500ms")
    with database.connect() as writer:
        transaction = writer.begin()
        writer.execute(_RUN, {"i": "r3"})  # an open writing transaction: the concurrent build has to wait for it
        with pytest.raises(OperationalError, match="lock timeout"):
            _upgrade("head")
        transaction.rollback()
    assert _revision(database) == BEFORE
    _upgrade("head")
    assert _index(database)[0] is True


@requires_schema
def test_with_earlier_revisions_in_the_same_upgrade_nothing_is_committed_early(database):
    """Leaving the transaction would commit what ran before. The deploy relies on a failed upgrade leaving no trace,
    so then the index is built inside the transaction."""
    _downgrade("0046_shared_limits")
    with _statements() as seen:
        _upgrade(REVISION)
    assert not any("CONCURRENTLY" in s for s in seen), seen
    assert any(s.startswith(f"CREATE INDEX IF NOT EXISTS {INDEX}") for s in seen)
    assert _index(database)[0] is True and _revision(database) == REVISION


@requires_schema
def test_a_failure_after_the_concurrent_build_leaves_the_revision_where_it_was(database):
    with database.begin() as conn:
        conn.execute(text("CREATE TABLE run_subscriptions (id int)"))  # the next revision cannot create its table
    with pytest.raises(ProgrammingError):
        _upgrade("head")
    assert _revision(database) == BEFORE and _index(database)[0] is True
    with database.begin() as conn:
        conn.execute(text("DROP TABLE run_subscriptions"))
    _upgrade("head")


@requires_schema
def test_a_caller_that_owns_the_transaction_gets_an_ordinary_build(database):
    """CONCURRENTLY cannot leave a transaction the caller opened (tests, programmatic upgrades)."""
    with _statements() as seen, database.begin() as conn:
        _upgrade(REVISION, conn)
    assert not any("CONCURRENTLY" in s for s in seen)
    assert _index(database)[0] is True
