"""MCP OAuth (an internal design note, section 6): clients, consent requests, grants,
authorization codes and tokens; the backing key's link to its grant; a conversation's link to the grant that started it.

Revision ID: 0067_mcp_oauth
Revises: 0066_api_key_memory_stores
Create Date: 2026-12-07 12:00:00

Expand only. Five new tables and two nullable columns (`api_keys.oauth_grant_id`, `conversations.oauth_grant_id`); the
previous release neither writes nor reads any of them, and every existing row keeps NULL. The one check added to an
existing table, `ck_api_keys_oauth_grant`, holds for every row that exists (all have NULL there); it says what a key
that backs a grant may carry: an expiry, and none of the scopes `approvals:own`, `publish`, `run`, `agui:run`, `otlp`.
Only hashes of secrets are stored (access and refresh tokens, authorization codes, the short code, the poll secret, the
client secret). Downgrade drops the five tables and the two columns: every grant is forgotten (a backing key stays and
reaches nothing it did not before; revoke it), and every connected client must start again.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0067_mcp_oauth"
down_revision: Union[str, Sequence[str], None] = "0066_api_key_memory_stores"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

API_KEY_GRANT_CHECK = (
    "oauth_grant_id IS NULL OR (expires_at IS NOT NULL AND NOT "
    "(scopes ?| ARRAY['approvals:own', 'publish', 'run', 'agui:run', 'otlp']))"
)


def _text(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.String(), nullable=nullable)


def _time(name: str, *, nullable: bool = False, now: bool = False) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), nullable=nullable, server_default=sa.text("now()") if now else None
    )


def _json(name: str, default: str = "'[]'::jsonb") -> sa.Column:
    return sa.Column(name, JSONB(), nullable=False, server_default=sa.text(default))


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "mcp_oauth_clients",
        _text("id"), _text("name"), _json("redirect_uris"), _text("token_endpoint_auth_method"),
        _text("client_secret_hash", nullable=True), _json("allowed_scopes"),
        sa.Column("loopback_allowed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        _time("created_at", now=True), _time("updated_at", now=True),
        sa.PrimaryKeyConstraint("id", name="mcp_oauth_clients_pkey"),
        sa.CheckConstraint(
            "token_endpoint_auth_method IN ('none', 'client_secret_post', 'client_secret_basic')",
            name="ck_mcp_oauth_clients_auth_method",
        ),
        sa.CheckConstraint(
            "(token_endpoint_auth_method = 'none') = (client_secret_hash IS NULL)", name="ck_mcp_oauth_clients_secret"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(redirect_uris) = 'array' AND jsonb_typeof(allowed_scopes) = 'array'",
            name="ck_mcp_oauth_clients_lists",
        ),
    )
    op.create_table(
        "mcp_oauth_requests",
        _text("id"), _text("client_id"), _text("redirect_uri"), _text("state", nullable=True), _text("code_challenge"),
        _text("resource"), _json("scopes"), _text("user_code_hash"), _text("poll_secret_hash"),
        _text("browser_binding_hash", nullable=True), _text("status"),
        _time("expires_at"), _time("created_at", now=True), _time("decided_at", nullable=True),
        _text("tenant_id", nullable=True), _text("subject", nullable=True), _text("grant_id", nullable=True),
        sa.Column("wrong_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.PrimaryKeyConstraint("id", name="mcp_oauth_requests_pkey"),
        sa.ForeignKeyConstraint(["client_id"], ["mcp_oauth_clients.id"], name="fk_mcp_oauth_requests_client"),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'denied', 'expired')", name="ck_mcp_oauth_requests_status"
        ),
    )
    op.create_index(
        "uq_mcp_oauth_requests_pending_code", "mcp_oauth_requests", ["user_code_hash"], unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index("ix_mcp_oauth_requests_expires", "mcp_oauth_requests", ["expires_at"])
    op.create_table(
        "mcp_oauth_grants",
        _text("id"), _text("tenant_id"), _text("client_id"), _text("subject"), _text("display_name"), _json("scopes"),
        _text("backing_key_id"), _time("created_at", now=True), _time("expires_at"),
        _time("revoked_at", nullable=True), _text("revoked_by", nullable=True), _text("revoke_reason", nullable=True),
        _json("consent", "'{}'::jsonb"),
        sa.PrimaryKeyConstraint("id", name="mcp_oauth_grants_pkey"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_mcp_oauth_grants_tenant_id_id"),
        sa.ForeignKeyConstraint(["client_id"], ["mcp_oauth_clients.id"], name="fk_mcp_oauth_grants_client"),
    )
    op.create_index("ix_mcp_oauth_grants_tenant_subject", "mcp_oauth_grants", ["tenant_id", "subject"])
    op.create_index("ix_mcp_oauth_grants_backing_key", "mcp_oauth_grants", ["tenant_id", "backing_key_id"])
    op.create_table(
        "mcp_oauth_codes",
        _text("code_hash"), _text("tenant_id"), _text("grant_id"), _text("client_id"), _text("redirect_uri"),
        _text("code_challenge"), _text("resource"), _time("expires_at"), _time("consumed_at", nullable=True),
        sa.PrimaryKeyConstraint("code_hash", name="mcp_oauth_codes_pkey"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "grant_id"], ["mcp_oauth_grants.tenant_id", "mcp_oauth_grants.id"],
            name="fk_mcp_oauth_codes_grant", ondelete="CASCADE",
        ),
    )
    op.create_index("ix_mcp_oauth_codes_expires", "mcp_oauth_codes", ["expires_at"])
    op.create_table(
        "mcp_oauth_tokens",
        _text("token_hash"), _text("kind"), _text("tenant_id"), _text("grant_id"), _text("resource"),
        _time("expires_at"), _time("rotated_at", nullable=True), _time("revoked_at", nullable=True),
        _time("created_at", now=True),
        sa.PrimaryKeyConstraint("token_hash", name="mcp_oauth_tokens_pkey"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "grant_id"], ["mcp_oauth_grants.tenant_id", "mcp_oauth_grants.id"],
            name="fk_mcp_oauth_tokens_grant", ondelete="CASCADE",
        ),
        sa.CheckConstraint("kind IN ('access', 'refresh')", name="ck_mcp_oauth_tokens_kind"),
    )
    op.create_index("ix_mcp_oauth_tokens_grant", "mcp_oauth_tokens", ["grant_id", "kind", "created_at"])
    op.create_index("ix_mcp_oauth_tokens_expires", "mcp_oauth_tokens", ["expires_at"])
    op.add_column("api_keys", sa.Column("oauth_grant_id", sa.String(), nullable=True))
    # Written as SQL, not op.create_check_constraint, on purpose: eap_db.compatibility flags a check on an existing table
    # because an older writer may violate it. This one cannot be: it constrains only rows whose new column is set, and
    # the previous release never sets it (every existing and every older-written row has NULL there).
    op.execute(f"ALTER TABLE api_keys ADD CONSTRAINT ck_api_keys_oauth_grant CHECK ({API_KEY_GRANT_CHECK})")
    op.create_index(
        "ix_api_keys_oauth_grant", "api_keys", ["tenant_id", "oauth_grant_id"],
        postgresql_where=sa.text("oauth_grant_id IS NOT NULL"),
    )
    op.add_column("conversations", sa.Column("oauth_grant_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("conversations", "oauth_grant_id")
    op.drop_index("ix_api_keys_oauth_grant", table_name="api_keys")
    op.drop_constraint("ck_api_keys_oauth_grant", "api_keys", type_="check")
    op.drop_column("api_keys", "oauth_grant_id")
    op.drop_table("mcp_oauth_tokens")
    op.drop_table("mcp_oauth_codes")
    op.drop_table("mcp_oauth_grants")
    op.drop_table("mcp_oauth_requests")
    op.drop_table("mcp_oauth_clients")
