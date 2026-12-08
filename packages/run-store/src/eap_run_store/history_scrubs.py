"""The pending scrubs of durable workflow history (0065_workflow_history_scrubs). All SQL of them.

DBOS keeps every step's result in its own database, so text that forgetting removes from the application database is
still there. The two databases share no transaction: `MemoryStore.forget_resource` and `delete_conversation` record the
affected runs here, in the transaction that removes the text, and a worker tick (`eap_worker.history_scrub`) scrubs
their history and removes the row. `scope` says how much of it:

    memory   the outputs of the steps that can hold memory text (`eap_worker.history_steps`)
    all      every payload of the run's workflows (the conversation was deleted)

Rows hold ids and codes only. A claim is a lease, so no transaction is open while the history is scrubbed."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Identity, Index, Integer, PrimaryKeyConstraint, String
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Mapped, Session, mapped_column

from eap_run_store.store import TERMINAL_RUN_STATUSES, Base

MEMORY = "memory"
ALL = "all"

_RECORD = text("INSERT INTO workflow_history_scrubs (tenant_id, run_id, scope) VALUES (:t, :r, :scope)")
_CLAIM = text(
    "WITH due AS (SELECT id FROM workflow_history_scrubs WHERE next_attempt_at <= clock_timestamp()"
    " ORDER BY next_attempt_at, id LIMIT :limit FOR UPDATE SKIP LOCKED)"
    " UPDATE workflow_history_scrubs s SET next_attempt_at = clock_timestamp() + :lease FROM due WHERE s.id = due.id"
    " RETURNING s.id, s.tenant_id, s.run_id, s.scope, s.attempts"
)
_FINISH = text("DELETE FROM workflow_history_scrubs WHERE id IN :ids").bindparams(bindparam("ids", expanding=True))
_DEFER = text(
    "UPDATE workflow_history_scrubs SET attempts = attempts + 1, last_error_code = :code,"
    " next_attempt_at = clock_timestamp() + :delay WHERE id = :id"
)
_UNFINISHED = text("SELECT id FROM runs WHERE id IN :ids AND status NOT IN :finished").bindparams(
    bindparam("ids", expanding=True), bindparam("finished", expanding=True)
)


class WorkflowHistoryScrubModel(Base):
    __tablename__ = "workflow_history_scrubs"

    id: Mapped[int] = mapped_column("id", BigInteger, Identity(), nullable=False)
    tenant_id: Mapped[str] = mapped_column("tenant_id", String, nullable=False)
    run_id: Mapped[str] = mapped_column("run_id", String, nullable=False)
    scope: Mapped[str] = mapped_column("scope", String, nullable=False)
    created_at: Mapped[datetime] = mapped_column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()"))
    attempts: Mapped[int] = mapped_column("attempts", Integer, nullable=False, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column("next_attempt_at", DateTime(timezone=True), nullable=False, server_default=text("now()"))
    last_error_code: Mapped[str | None] = mapped_column("last_error_code", String, nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("id", name="workflow_history_scrubs_pkey"),
        CheckConstraint("scope IN ('memory', 'all')", name="ck_workflow_history_scrubs_scope"),
        Index("ix_workflow_history_scrubs_due", "next_attempt_at", "id"),
    )


@dataclass(frozen=True)
class ScrubRow:
    id: int
    tenant_id: str
    run_id: str
    scope: str
    attempts: int


def record_scrubs(session: Session, tenant_id: str, run_ids: Sequence[str], scope: str) -> None:
    """Record, in the caller's transaction, that the history of these runs must be scrubbed."""
    if run_ids:
        session.execute(_RECORD, [{"t": tenant_id, "r": str(run_id), "scope": scope} for run_id in run_ids])


class HistoryScrubStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def claim(self, limit: int, lease: timedelta) -> list[ScrubRow]:
        """Lease at most `limit` due rows (of every tenant: the scrub is the platform's own)."""
        with self.engine.begin() as conn:
            found = conn.execute(_CLAIM, {"limit": limit, "lease": lease}).all()
        return sorted((ScrubRow(*row) for row in found), key=lambda r: r.id)

    def finish(self, ids: Sequence[int]) -> None:
        if ids:
            with self.engine.begin() as conn:
                conn.execute(_FINISH, {"ids": list(ids)})

    def defer(self, row_id: int, error_code: str, retry_in: timedelta) -> None:
        """Keep the row and try again after `retry_in`. `error_code` is a short word, never a database's text."""
        with self.engine.begin() as conn:
            conn.execute(_DEFER, {"id": row_id, "code": error_code, "delay": retry_in})

    def unfinished_runs(self, ids: Sequence[str]) -> set[str]:
        """Of `ids` (run ids of any tenant, for the platform's own sweeps), those of runs that are not finished."""
        if not ids:
            return set()
        with self.engine.connect() as conn:
            return set(conn.execute(
                _UNFINISHED, {"ids": [str(i) for i in ids], "finished": sorted(TERMINAL_RUN_STATUSES)}
            ).scalars())


__all__ = ["ALL", "MEMORY", "HistoryScrubStore", "ScrubRow", "WorkflowHistoryScrubModel", "record_scrubs"]
