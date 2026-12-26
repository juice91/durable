"""0073_connection_services: `settings_connections.service` and `last_used_at`, and the kinds `none` and `basic`."""

from __future__ import annotations

import json
import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from eap_db.testing import SCHEMA_ENV, create_schema, drop_schema, schema_url

pytestmark = pytest.mark.skipif(
    not os.environ.get(SCHEMA_ENV), reason="needs the eap_db pytest plugin's migrated schema (dev Postgres)"
)

_KEPT = "SELECT id, kind, config, credential_refs, revision, updated_at FROM settings_connections ORDER BY id"


def _base_url() -> str:
    url = make_url(os.environ.get("EAP_TEST_DATABASE_URL", ""))
    return url.set(query={k: v for k, v in url.query.items() if k != "options"}).render_as_string(hide_password=False)


def _connection(conn, cid: str, kind: str, config: dict | None = None) -> None:
    """An insert that names no `service`, as the previous release writes it."""
    conn.execute(
        text(
            "INSERT INTO settings_connections (tenant_id, id, name, kind, config, credential_refs)"
            " VALUES ('t1', :c, :c, :k, CAST(:config AS jsonb), '{\"token\": \"secret:fake\"}')"
        ),
        {"c": cid, "k": kind, "config": json.dumps(config or {})},
    )


def test_upgrade_fills_the_service_and_changes_no_existing_value():
    from alembic import command

    from eap_db import alembic_config

    base = _base_url()
    schema = f"eap_test_0073_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base)
    with admin.begin() as conn:
        create_schema(conn, schema)
    engine = create_engine(schema_url(base, schema))
    try:
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "0072_run_secret_names")
            _connection(conn, "gh", "api_token", {"provider": "github"})
            _connection(conn, "ti", "oauth2_client_credentials", {"provider": "acme_catalog"})
            _connection(conn, "bare", "api_token")
        with engine.connect() as conn:
            before = conn.execute(text(_KEPT)).all()
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "0073_connection_services")
        with engine.begin() as conn:
            assert conn.execute(text(_KEPT)).all() == before
            rows = conn.execute(text("SELECT id, service, last_used_at FROM settings_connections ORDER BY id")).all()
            assert [tuple(r) for r in rows] == [
                ("bare", "custom", None), ("gh", "github", None), ("ti", "acme_catalog", None),
            ]
            _connection(conn, "old-code", "api_token", {"provider": "github"})
            assert conn.execute(text("SELECT service FROM settings_connections WHERE id = 'old-code'")).scalar() == "custom"
            _connection(conn, "open", "none")
            _connection(conn, "pair", "basic")
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                _connection(conn, "magic", "magic")
        with engine.begin() as conn:
            command.downgrade(alembic_config(conn), "0072_run_secret_names")
        with engine.begin() as conn:
            assert {r[0] for r in conn.execute(text("SELECT id FROM settings_connections"))} == {"gh", "ti", "bare", "old-code"}
    finally:
        engine.dispose()
        drop_schema(base, schema)
        admin.dispose()
