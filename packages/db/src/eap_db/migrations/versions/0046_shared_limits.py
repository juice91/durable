"""Rate buckets and concurrency leases that every API process shares.

Revision ID: 0046_shared_limits
Revises: 0045_worker_executors
Create Date: 2026-11-28 18:00:00

`rate_limit_buckets` holds one token bucket per (limiter, hashed key); `concurrency_leases` one row per slot in
use, with the time it expires unless its process renews it. Both are platform state with a lifetime of minutes,
so they are UNLOGGED: no WAL per check, and Postgres empties them after a crash (a bucket starts full again; a
live process's next heartbeat puts its leases back). Keys are digests: no client address or principal is stored.

`eap_acquire_lease` counts and inserts under a per-limiter advisory lock. It is a function so that an acquire is
one round trip: each statement inside it takes a new snapshot, taken after the lock, which one plain SQL
statement could not do. Downgrade drops all three.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0046_shared_limits"
down_revision: Union[str, Sequence[str], None] = "0045_worker_executors"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "rate_limit_buckets",
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("key_hash", sa.String(), nullable=False),
        sa.Column("tokens", sa.Float(), nullable=False),
        sa.Column("allowed", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("scope", "key_hash", name="pk_rate_limit_buckets"),
        prefixes=["UNLOGGED"],
    )
    op.create_index("ix_rate_limit_buckets_updated_at", "rate_limit_buckets", ["updated_at"])
    op.create_table(
        "concurrency_leases",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("key_hash", sa.String(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_concurrency_leases"),
        prefixes=["UNLOGGED"],
    )
    op.create_index("ix_concurrency_leases_scope", "concurrency_leases", ["scope", "key_hash"])
    op.execute(
        """
        CREATE FUNCTION eap_acquire_lease(
            p_id uuid, p_scope text, p_key text, p_max_global integer, p_max_key integer, p_ttl double precision
        ) RETURNS boolean LANGUAGE plpgsql AS $$
        DECLARE
            held_global bigint;
            held_key bigint;
        BEGIN
            PERFORM pg_advisory_xact_lock(hashtextextended('eap.leases:' || p_scope, 0));
            DELETE FROM concurrency_leases WHERE scope = p_scope AND expires_at <= clock_timestamp();
            SELECT count(*), count(*) FILTER (WHERE key_hash = p_key) INTO held_global, held_key
                FROM concurrency_leases WHERE scope = p_scope;
            IF held_global >= p_max_global OR held_key >= p_max_key THEN
                RETURN false;
            END IF;
            INSERT INTO concurrency_leases (id, scope, key_hash, expires_at)
                VALUES (p_id, p_scope, p_key, clock_timestamp() + make_interval(secs => p_ttl));
            RETURN true;
        END
        $$
        """
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION eap_acquire_lease(uuid, text, text, integer, integer, double precision)")
    op.drop_table("concurrency_leases")
    op.drop_table("rate_limit_buckets")
