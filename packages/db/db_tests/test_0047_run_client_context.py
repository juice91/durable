"""0047_run_client_context: existing runs keep their rows (client_context NULL) and a clean round trip."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from eap_db.testing import SCHEMA_ENV, create_schema, drop_schema, schema_url

requires_schema = pytest.mark.skipif(
    not os.environ.get(SCHEMA_ENV), reason="needs the eap_db pytest plugin's migrated schema (dev Postgres)"
)

_RUN = (
    "INSERT INTO runs (id, tenant_id, kind, agent_id, agent_version, status, input, created_at, updated_at)"
    " VALUES (:id, 't1', 'agent', 'ag', 1, 'queued', 'hi', now(), now())"
)
_HAS_COLUMN = (
    "SELECT count(*) FROM information_schema.columns WHERE table_name = 'runs'"
    " AND column_name = 'client_context' AND table_schema = current_schema()"
)


def _base_url() -> str:
    url = make_url(os.environ.get("EAP_TEST_DATABASE_URL", ""))
    return url.set(query={k: v for k, v in url.query.items() if k != "options"}).render_as_string(hide_password=False)


@requires_schema
def test_client_context_revision_round_trip():
    from alembic import command

    from eap_db import alembic_config

    base = _base_url()
    schema = f"eap_test_0047_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base)
    with admin.begin() as conn:
        create_schema(conn, schema)
    engine = create_engine(schema_url(base, schema))
    try:
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "0046_shared_limits")
            conn.execute(text(_RUN), {"id": "old"})
            assert conn.execute(text(_HAS_COLUMN)).scalar_one() == 0
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "0047_run_client_context")
            assert conn.execute(text("SELECT client_context IS NULL FROM runs WHERE id = 'old'")).scalar_one() is True
        with engine.begin() as conn:
            command.downgrade(alembic_config(conn), "0046_shared_limits")
            assert conn.execute(text(_HAS_COLUMN)).scalar_one() == 0
            assert conn.execute(text("SELECT count(*) FROM runs")).scalar_one() == 1
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "head")
            assert conn.execute(text(_HAS_COLUMN)).scalar_one() == 1
    finally:
        engine.dispose()
        admin.dispose()
        drop_schema(base, schema)
