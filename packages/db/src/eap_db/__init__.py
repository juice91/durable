"""Alembic owns the eap_app schema; this module is what the API and worker need at startup.

Only Alembic and SQLAlchemy are imported here. The model modules (eap_api, eap_run_store,
eap_worker) are imported by `eap_db.metadata`, which only the migration environment and tests use,
so importing `eap_db` from an app never pulls another app's code in.
"""

from __future__ import annotations

import logging

from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Connection, Engine

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
UPGRADE_COMMAND = "uv run alembic -c packages/db/alembic.ini upgrade head"
NOT_AT_HEAD_MESSAGE = f"database schema is not at the latest migration; run: {UPGRADE_COMMAND}"


class SchemaNotAtHead(RuntimeError):
    """The eap_app database is not at the latest Alembic revision (or was never migrated)."""


def alembic_config(connection: Connection | None = None) -> Config:
    """An Alembic Config pointing at the packaged migrations.

    With `connection`, env.py migrates through it (tests, programmatic upgrades); without it,
    env.py reads EAP_DATABASE_URL, exactly like `alembic -c packages/db/alembic.ini`.
    """
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    if connection is not None:
        cfg.attributes["connection"] = connection
    return cfg


def head_revisions() -> set[str]:
    return set(ScriptDirectory.from_config(alembic_config()).get_heads())


def current_revisions(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        return set(MigrationContext.configure(conn).get_current_heads())


def schema_is_ahead(current: set[str]) -> bool:
    """Whether the database is at revisions this build does not have: a later release migrated it."""
    script = ScriptDirectory.from_config(alembic_config())
    known = {revision.revision for revision in script.walk_revisions()}
    return bool(current) and not current & known


def require_schema_at_head(engine: Engine, *, allow_newer: bool = False) -> None:
    """Fail fast unless the database is exactly at the latest migration.

    `allow_newer` also accepts a database a later release has migrated: a worker of an older application version that
    runs beside the new one (deploy/scripts/up.sh does that only across migrations that expand, README.md "Compatible
    migrations"). A database behind this build is refused either way.

    Raises SchemaNotAtHead naming the command that fixes it. Connection errors propagate as-is.
    """
    current = current_revisions(engine)
    heads = head_revisions()
    if current != heads:
        if allow_newer and schema_is_ahead(current):
            logging.getLogger("eap_db").warning(
                "the database is at a later revision (%s) than this build (%s); serving it as an older release",
                ", ".join(sorted(current)), ", ".join(sorted(heads)),
            )
            return
        found = ", ".join(sorted(current)) or "none (not under Alembic)"
        raise SchemaNotAtHead(f"{NOT_AT_HEAD_MESSAGE} (database revision: {found}; latest: {', '.join(sorted(heads))})")


__all__ = [
    "MIGRATIONS_DIR",
    "NOT_AT_HEAD_MESSAGE",
    "SchemaNotAtHead",
    "UPGRADE_COMMAND",
    "alembic_config",
    "current_revisions",
    "head_revisions",
    "require_schema_at_head",
    "schema_is_ahead",
]
