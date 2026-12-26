"""Migration 0071_eval_trials: from 0070, up (existing rows are trial 0), in step with the models, the old insert still
works, and down again."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text

from eap_db.metadata import schema_diff
from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema

CASE = "22222222-2222-2222-2222-222222222222"
OLD_INSERT = text(
    "INSERT INTO eval_case_results (tenant_id, run_id, case_id, case_name, position, status)"
    " VALUES ('t1', 'e1', :c, 'case', 0, 'passed') ON CONFLICT ON CONSTRAINT eval_case_results_pkey DO NOTHING"
)


@pytest.fixture
def schema_engine():
    base = _base_url()
    schema = f"eap_test_0071_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base)
    with admin.begin() as conn:
        create_schema(conn, schema)
    admin.dispose()
    engine = create_engine(schema_url(base, schema))
    try:
        yield engine
    finally:
        engine.dispose()
        drop_schema(base, schema)


def _eval_run(conn) -> None:
    suite = str(uuid.uuid4())
    conn.execute(text(
        "INSERT INTO eval_suites (id, tenant_id, agent_id, name) VALUES (:s, 't1', 'ag', 'smoke')"
    ), {"s": suite})
    conn.execute(text(
        "INSERT INTO runs (id, tenant_id, kind, agent_id, agent_version, eval_suite_id, status, input, created_at,"
        " updated_at) VALUES ('e1', 't1', 'eval', 'ag', 1, :s, 'completed', '{}', now(), now())"
    ), {"s": suite})


@requires_schema
def test_existing_rows_are_trial_zero_the_old_insert_stays_idempotent_and_down_restores_the_key(schema_engine):
    from alembic import command

    from eap_db import alembic_config

    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "0070_operation_proposals")
        _eval_run(conn)
        conn.execute(OLD_INSERT, {"c": CASE})
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "0071_eval_trials")
        assert conn.execute(text("SELECT trial FROM eval_case_results")).scalars().all() == [0]
        # 0072's column, 0073's two, 0074's originals
        later = ("'secret_names'", "'settings_connections'", "kb_documents", "kb_original_blobs")
        assert [d for d in schema_diff(conn) if not any(name in repr(d) for name in later)] == []
        # The previous release's insert names no trial: it writes trial 0 and conflicts on the same key.
        conn.execute(OLD_INSERT, {"c": CASE})
        assert conn.execute(text("SELECT count(*) FROM eval_case_results")).scalar_one() == 1
        conn.execute(text(
            "INSERT INTO eval_case_results (tenant_id, run_id, case_id, trial, case_name, position, status)"
            " VALUES ('t1', 'e1', :c, 1, 'case', 0, 'failed')"
        ), {"c": CASE})
        assert conn.execute(text("SELECT count(*) FROM eval_case_results")).scalar_one() == 2
        conn.execute(OLD_INSERT, {"c": CASE})
        assert conn.execute(text("SELECT count(*) FROM eval_case_results")).scalar_one() == 2
        conn.execute(text("DELETE FROM eval_case_results WHERE trial = 1"))
    with schema_engine.begin() as conn:
        command.downgrade(alembic_config(conn), "0070_operation_proposals")
        columns = set(conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'eval_case_results'"
        )).scalars())
        assert "trial" not in columns
        assert conn.execute(text("SELECT count(*) FROM eval_case_results")).scalar_one() == 1
