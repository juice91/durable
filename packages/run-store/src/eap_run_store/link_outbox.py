"""The outbox of resource links (0063_authz_link_outbox). All SQL of it.

The database writes the rows: a trigger on every table of a linked resource (`eap_run_store.iam_catalog`) records a
`link` for an insert and an `unlink` for a delete, in the transaction of the row. A delivery claims rows (a lease, so
no transaction is open while the policy engine is called), then finishes, fails or releases them.

Order: the rows of one resource are handed out by id, and none while an earlier one is leased or backing off. Claims are
serialised by a transaction advisory lock (it works behind a pooler in transaction mode), so two deliveries never
split a resource's rows between them."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Identity, Index, Integer, PrimaryKeyConstraint, String
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Mapped, mapped_column

from eap_run_store.store import Base

LINK = "link"
UNLINK = "unlink"

_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended('eap.iam_link_outbox', 0))")
_CLAIM = text(
    "WITH due AS ("
    " SELECT o.id FROM authz_link_outbox o WHERE o.next_attempt_at <= clock_timestamp()"
    "  AND NOT EXISTS (SELECT 1 FROM authz_link_outbox e WHERE e.tenant_id = o.tenant_id AND e.kind = o.kind"
    "   AND e.resource_id = o.resource_id AND e.id < o.id AND e.next_attempt_at > clock_timestamp())"
    " ORDER BY o.id LIMIT :limit FOR UPDATE SKIP LOCKED)"
    " UPDATE authz_link_outbox o SET next_attempt_at = clock_timestamp() + :lease FROM due WHERE o.id = due.id"
    " RETURNING o.id, o.tenant_id, o.kind, o.resource_id, o.op, o.attempts"
)
_IDS = bindparam("ids", expanding=True)
_FINISH = text("DELETE FROM authz_link_outbox WHERE id IN :ids").bindparams(_IDS)
_RELEASE = text("UPDATE authz_link_outbox SET next_attempt_at = clock_timestamp() WHERE id IN :ids").bindparams(_IDS)
_FAIL = text(
    "UPDATE authz_link_outbox SET attempts = attempts + 1, last_error_code = :code,"
    " next_attempt_at = clock_timestamp() + :delay WHERE id = :id"
)
_PENDING = text(
    "SELECT id FROM authz_link_outbox WHERE tenant_id = :t AND kind = :kind AND resource_id = :resource ORDER BY id"
)
_UNCLAIMED = text(
    "SELECT id FROM authz_link_outbox WHERE id IN :ids AND next_attempt_at <= clock_timestamp() FOR UPDATE"
).bindparams(_IDS)


class AuthzLinkOutboxModel(Base):
    __tablename__ = "authz_link_outbox"

    id: Mapped[int] = mapped_column("id", BigInteger, Identity(), nullable=False)
    tenant_id: Mapped[str] = mapped_column("tenant_id", String, nullable=False)
    kind: Mapped[str] = mapped_column("kind", String, nullable=False)
    resource_id: Mapped[str] = mapped_column("resource_id", String, nullable=False)
    op: Mapped[str] = mapped_column("op", String, nullable=False)
    created_at: Mapped[datetime] = mapped_column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()"))
    attempts: Mapped[int] = mapped_column("attempts", Integer, nullable=False, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column("next_attempt_at", DateTime(timezone=True), nullable=False, server_default=text("now()"))
    last_error_code: Mapped[str | None] = mapped_column("last_error_code", String, nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("id", name="authz_link_outbox_pkey"),
        CheckConstraint("op IN ('link', 'unlink')", name="ck_authz_link_outbox_op"),
        Index("ix_authz_link_outbox_resource", "tenant_id", "kind", "resource_id", "id"),
    )


@dataclass(frozen=True)
class OutboxRow:
    id: int
    tenant_id: str
    kind: str
    resource_id: str
    op: str
    attempts: int


class LinkOutboxStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def claim(self, limit: int, lease: timedelta) -> list[OutboxRow]:
        """Lease at most `limit` due rows, oldest first (of every tenant: the delivery is the platform's own)."""
        with self.engine.begin() as conn:
            conn.execute(_LOCK)
            found = conn.execute(_CLAIM, {"limit": limit, "lease": lease}).all()
        return sorted((OutboxRow(*row) for row in found), key=lambda r: r.id)

    def finish(self, ids: Sequence[int]) -> None:
        """The rows were delivered (or can never be): remove them."""
        self._by_ids(_FINISH, ids)

    def release(self, ids: Sequence[int]) -> None:
        """Rows claimed and not tried: due again at once."""
        self._by_ids(_RELEASE, ids)

    def fail(self, row_id: int, error_code: str, retry_in: timedelta) -> None:
        """Keep the row, count the attempt and try again after `retry_in`. `error_code` is a short word, never a text
        the engine answered."""
        with self.engine.begin() as conn:
            conn.execute(_FAIL, {"id": row_id, "code": error_code, "delay": retry_in})

    def pending(self, tenant_id: str, kind: str, resource_id: str) -> list[int]:
        """The ids of one resource's rows, oldest first."""
        with self.engine.connect() as conn:
            return list(conn.execute(_PENDING, {"t": tenant_id, "kind": kind, "resource": resource_id}).scalars())

    def settle(self, ids: Sequence[int]) -> bool:
        """Remove these rows because the caller did their work itself, and only if every one of them is still there and
        unclaimed: a row a delivery holds, or one that is backing off, stays (with the rest) for the delivery."""
        if not ids:
            return False
        with self.engine.begin() as conn:
            conn.execute(_LOCK)
            if len(conn.execute(_UNCLAIMED, {"ids": list(ids)}).all()) != len(ids):
                return False
            conn.execute(_FINISH, {"ids": list(ids)})
        return True

    def _by_ids(self, statement, ids: Sequence[int]) -> None:
        if not ids:
            return
        with self.engine.begin() as conn:
            conn.execute(statement, {"ids": list(ids)})


__all__ = ["LINK", "UNLINK", "AuthzLinkOutboxModel", "LinkOutboxStore", "OutboxRow"]
