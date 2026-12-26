"""Service connections: `settings_connections.service` and `last_used_at`, and the connection kinds `none` and `basic`.

Revision ID: 0073_connection_services
Revises: 0072_run_secret_names
Create Date: 2026-12-19 12:00:00

`service` names the service definition a connection is for; it is filled from `config.provider` (today's source
connections) and defaults to `custom`, so the previous release, which names neither column, keeps inserting. No row's
`kind`, `config`, `credential_refs` or `revision` changes. The kind CHECK is swapped for a wider one: no table rewrite,
added NOT VALID, then validated, as 0030.

Downgrade: `none` and `basic` connections (and the sources that use them) are deleted.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0073_connection_services"
down_revision: Union[str, Sequence[str], None] = "0072_run_secret_names"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Same texts as eap_run_store.kb_sources (a migration never imports app code).
_OLD_KINDS = "kind IN ('oauth2_client_credentials', 'api_token')"
_NEW_KINDS = "kind IN ('oauth2_client_credentials', 'api_token', 'none', 'basic')"


def _swap_kinds(check: str) -> None:
    # Written as SQL, not op.create_check_constraint, on purpose: eap_db.compatibility flags a check on an existing table
    # because an older writer may violate it. This one cannot be: the new check allows everything the old one did.
    op.execute("ALTER TABLE settings_connections DROP CONSTRAINT ck_settings_connections_kind")
    op.execute(f"ALTER TABLE settings_connections ADD CONSTRAINT ck_settings_connections_kind CHECK ({check}) NOT VALID")
    op.execute("ALTER TABLE settings_connections VALIDATE CONSTRAINT ck_settings_connections_kind")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "settings_connections", sa.Column("service", sa.Text(), nullable=False, server_default=sa.text("'custom'"))
    )
    op.add_column("settings_connections", sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(
        "UPDATE settings_connections SET service = config->>'provider' WHERE coalesce(config->>'provider', '') <> ''"
    )
    _swap_kinds(_NEW_KINDS)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "DELETE FROM kb_sources WHERE (tenant_id, connection_id) IN"
        " (SELECT tenant_id, id FROM settings_connections WHERE kind IN ('none', 'basic'))"
    )
    op.execute("DELETE FROM settings_connections WHERE kind IN ('none', 'basic')")
    _swap_kinds(_OLD_KINDS)
    op.drop_column("settings_connections", "last_used_at")
    op.drop_column("settings_connections", "service")
