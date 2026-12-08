"""The outbox of resource links: the database records every linked resource that appears or goes (docs/iam.md).

Revision ID: 0063_authz_link_outbox
Revises: 0062_import_resolutions
Create Date: 2026-12-04 12:00:00

Expand only: one new table, one trigger function and three triggers on each table of a linked resource. The previous
release keeps working: its inserts and deletes also write an outbox row, which waits until a worker of this release
delivers it. `authz_link_outbox` has no foreign key into a resource table (an `unlink` outlives its resource).

The rows are written by the database, so no code path can create or delete a resource without them: AFTER INSERT writes
`link`, AFTER DELETE writes `unlink`, and an UPDATE that changes a row's tenant or id (no application code does) writes
both. Archiving and revoking are not deletes. TRUNCATE fires no row trigger. The tables are the kinds of
`eap_run_store.iam_catalog`; a test there fails when a kind has no trigger. A later kind adds its own in a new
migration. Downgrade drops the triggers, the function and the table.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0063_authz_link_outbox"
down_revision: Union[str, Sequence[str], None] = "0062_import_resolutions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (table, resource kind, id column)
LINKED = (
    ("agents", "agent", "id"),
    ("workflows", "workflow", "id"),
    ("knowledge_bases", "knowledge_base", "id"),
    ("tenant_secrets", "secret", "name"),
    ("workflow_schedules", "schedule", "id"),
    ("mcp_servers", "mcp_server", "id"),
    ("api_keys", "api_key", "id"),
)

# The table is named through TG_TABLE_SCHEMA, so a write from a session with another search_path records its row too.
FUNCTION = """
CREATE FUNCTION authz_link_outbox_record() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    insert_row text := format(
        'INSERT INTO %I.authz_link_outbox (tenant_id, kind, resource_id, op) VALUES ($1, $2, $3, $4)', TG_TABLE_SCHEMA);
BEGIN
    IF TG_OP <> 'INSERT' THEN
        EXECUTE insert_row USING OLD.tenant_id::text, TG_ARGV[0], to_jsonb(OLD) ->> TG_ARGV[1], 'unlink';
    END IF;
    IF TG_OP <> 'DELETE' THEN
        EXECUTE insert_row USING NEW.tenant_id::text, TG_ARGV[0], to_jsonb(NEW) ->> TG_ARGV[1], 'link';
    END IF;
    RETURN NULL;
END
$$
"""


def upgrade() -> None:
    op.create_table(
        "authz_link_outbox",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("resource_id", sa.String(), nullable=False),
        sa.Column("op", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("last_error_code", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="authz_link_outbox_pkey"),
        sa.CheckConstraint("op IN ('link', 'unlink')", name="ck_authz_link_outbox_op"),
    )
    op.create_index(
        "ix_authz_link_outbox_resource", "authz_link_outbox", ["tenant_id", "kind", "resource_id", "id"])
    op.execute(FUNCTION)
    for table, kind, key in LINKED:
        call = f"EXECUTE FUNCTION authz_link_outbox_record('{kind}', '{key}')"
        op.execute(f"CREATE TRIGGER trg_authz_link_insert AFTER INSERT ON {table} FOR EACH ROW {call}")
        op.execute(f"CREATE TRIGGER trg_authz_link_delete AFTER DELETE ON {table} FOR EACH ROW {call}")
        op.execute(
            f"CREATE TRIGGER trg_authz_link_rekey AFTER UPDATE OF tenant_id, {key} ON {table} FOR EACH ROW"
            f" WHEN (OLD.tenant_id IS DISTINCT FROM NEW.tenant_id OR OLD.{key} IS DISTINCT FROM NEW.{key}) {call}"
        )


def downgrade() -> None:
    for table, _, _ in LINKED:
        for name in ("insert", "delete", "rekey"):
            op.execute(f"DROP TRIGGER IF EXISTS trg_authz_link_{name} ON {table}")
    op.execute("DROP FUNCTION IF EXISTS authz_link_outbox_record()")
    op.drop_table("authz_link_outbox")
