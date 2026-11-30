"""Connected accounts (docs/design/connected-accounts.md, section 3).

Revision ID: 0057_connected_accounts
Revises: 0056_restore_quiesce
Create Date: 2026-11-30 18:00:00

New tables only: `integration_oauth_clients` (a tenant's OAuth client per provider, the secret as a reference),
`integration_apps`, `connected_accounts` (one account at a provider per person, credential and address sealed),
`app_connections` (which accounts an app uses for a person) and `oauth_flows` (connect attempts, pruned after a day).
Downgrade drops them: every connection is forgotten here, and the provider is not told.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0057_connected_accounts"
down_revision: Union[str, Sequence[str], None] = "0056_restore_quiesce"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _text(name: str, *, nullable: bool = False, default: str | None = None) -> sa.Column:
    return sa.Column(name, sa.String(), nullable=nullable, server_default=None if default is None else sa.text(default))


def _time(name: str, *, nullable: bool = False, now: bool = False) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), nullable=nullable, server_default=sa.text("now()") if now else None
    )


def _list(name: str) -> sa.Column:
    return sa.Column(name, JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb"))


def _sealed(name: str, *, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.LargeBinary(), nullable=nullable)


def _int(name: str, default: str = "1") -> sa.Column:
    return sa.Column(name, sa.Integer(), nullable=False, server_default=sa.text(default))


def _flag(name: str, default: str) -> sa.Column:
    return sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.text(default))


def upgrade() -> None:
    op.create_table(
        "integration_oauth_clients",
        _text("tenant_id"), _text("provider"), _text("client_id"), _text("client_secret_ref"), _list("capabilities"),
        _text("broken_code", nullable=True), _int("revision"), _time("created_at", now=True),
        _time("updated_at", now=True),
        sa.PrimaryKeyConstraint("tenant_id", "provider", name="integration_oauth_clients_pkey"),
    )
    op.create_index(
        "ix_integration_oauth_clients_secret", "integration_oauth_clients", ["tenant_id", "client_secret_ref"]
    )
    op.create_table(
        "integration_apps",
        _text("tenant_id"), _text("id"), _text("slug"), _text("title"), _text("summary", default="''"), _text("kind"),
        _text("provider", nullable=True), _list("capabilities"), _text("directory_id", nullable=True),
        _text("bot_access", default="'admin'"), _flag("enabled", "true"), _int("revision"),
        _time("created_at", now=True), _time("updated_at", now=True),
        sa.PrimaryKeyConstraint("tenant_id", "id", name="integration_apps_pkey"),
        sa.UniqueConstraint("tenant_id", "slug", name="uq_integration_apps_tenant_slug"),
        sa.CheckConstraint("kind IN ('oauth', 'personal_key', 'none')", name="ck_integration_apps_kind"),
        sa.CheckConstraint("bot_access IN ('admin', 'any_owner')", name="ck_integration_apps_bot_access"),
    )
    op.create_table(
        "connected_accounts",
        _text("tenant_id"), _text("id"), _text("subject"), _text("provider"), _text("provider_account_id"),
        _sealed("address_sealed"), _text("address_key_id", nullable=True), _sealed("credential_sealed"),
        _text("credential_key_id", nullable=True), _list("granted_scopes"), _text("status", default="'active'"),
        _text("status_reason", nullable=True), _int("token_version"),
        _time("refresh_lease_until", nullable=True), _time("revoke_requested_at", nullable=True),
        _time("not_member_since", nullable=True), _time("connected_at", now=True), _time("updated_at", now=True),
        _time("last_used_at", nullable=True), _time("revoked_at", nullable=True),
        sa.PrimaryKeyConstraint("tenant_id", "id", name="connected_accounts_pkey"),
        sa.UniqueConstraint(
            "tenant_id", "subject", "provider", "provider_account_id", name="uq_connected_accounts_person_account"
        ),
        sa.CheckConstraint(
            "status IN ('active', 'needs_reauth', 'revoking', 'revoked')", name="ck_connected_accounts_status"
        ),
    )
    op.create_index(
        "ix_connected_accounts_revoking", "connected_accounts", ["status"],
        postgresql_where=sa.text("status = 'revoking'"),
    )
    op.create_table(
        "app_connections",
        _text("tenant_id"), _text("subject"), _text("app_id"), _text("account_id"), _flag("is_default", "false"),
        _time("connected_at", now=True),
        sa.PrimaryKeyConstraint("tenant_id", "subject", "app_id", "account_id", name="app_connections_pkey"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "app_id"], ["integration_apps.tenant_id", "integration_apps.id"],
            name="fk_app_connections_app", ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "account_id"], ["connected_accounts.tenant_id", "connected_accounts.id"],
            name="fk_app_connections_account", ondelete="CASCADE",
        ),
    )
    op.create_index(
        "uq_app_connections_default", "app_connections", ["tenant_id", "subject", "app_id"], unique=True,
        postgresql_where=sa.text("is_default"),
    )
    op.create_index("ix_app_connections_account", "app_connections", ["tenant_id", "account_id"])
    op.create_table(
        "oauth_flows",
        _text("id"), _text("tenant_id"), _text("subject"), _text("app_id"), _text("provider"), _text("state_hash"),
        _text("ticket_hash", nullable=True), _sealed("verifier_sealed", nullable=False), _text("verifier_key_id"),
        _sealed("code_sealed"), _text("code_key_id", nullable=True), _list("scopes"), _text("return_to"),
        _text("account_id", nullable=True), _flag("another_account", "false"), _time("created_at", now=True),
        _time("expires_at"), _time("callback_at", nullable=True), _time("completed_at", nullable=True),
        sa.PrimaryKeyConstraint("id", name="oauth_flows_pkey"),
        sa.UniqueConstraint("state_hash", name="uq_oauth_flows_state"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "app_id"], ["integration_apps.tenant_id", "integration_apps.id"],
            name="fk_oauth_flows_app", ondelete="CASCADE",
        ),
    )
    op.create_index("ix_oauth_flows_expires", "oauth_flows", ["expires_at"])


def downgrade() -> None:
    for table in ("oauth_flows", "app_connections", "connected_accounts", "integration_apps", "integration_oauth_clients"):
        op.drop_table(table)
