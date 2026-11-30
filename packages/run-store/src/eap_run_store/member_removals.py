"""Admins the platform has just taken away, per tenant.

The identity provider's list of members can lag behind its writes (ZITADEL's grant search reads a projection, measured up
to about a minute behind), so a last-admin check on that list alone can still count an admin who is already gone. The
API records a demotion or removal here BEFORE it writes it, and does not count a recorded member as an admin until
the entry expires or the platform makes them an admin again. The record only ever takes admins away from a check."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, String, delete, func, literal_column, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Mapped, mapped_column, sessionmaker

from eap_run_store.store import Base

WINDOW_SECONDS = 600  # ten times the longest lag measured


class MemberAdminRemovalModel(Base):
    __tablename__ = "member_admin_removals"

    tenant_id: Mapped[str] = mapped_column(String, primary_key=True)
    member_id: Mapped[str] = mapped_column(String, primary_key=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class MemberAdminRemovals:
    """Times are the database's, so the replicas' clocks do not matter."""

    def __init__(self, engine: Engine, *, window_seconds: int = WINDOW_SECONDS) -> None:
        self.Session = sessionmaker(engine)
        self._cutoff = func.now() - func.make_interval(0, 0, 0, 0, 0, 0, window_seconds)

    def record(self, tenant_id: str, member_id: str) -> bool:
        """Record (or renew) the member; True when no live entry existed. Drops the tenant's expired entries."""
        model = MemberAdminRemovalModel
        with self.Session.begin() as session:
            session.execute(delete(model).where(model.tenant_id == tenant_id, model.recorded_at <= self._cutoff))
            return bool(session.execute(
                insert(model)
                .values(tenant_id=tenant_id, member_id=member_id)
                .on_conflict_do_update(index_elements=["tenant_id", "member_id"], set_={"recorded_at": func.now()})
                .returning(literal_column("(xmax = 0)"))  # Postgres: true for an inserted row, false for an updated one
            ).scalar_one())

    def recent(self, tenant_id: str) -> frozenset[str]:
        model = MemberAdminRemovalModel
        with self.Session() as session:
            return frozenset(session.execute(
                select(model.member_id).where(model.tenant_id == tenant_id, model.recorded_at > self._cutoff)
            ).scalars())

    def discard(self, tenant_id: str, member_id: str) -> None:
        model = MemberAdminRemovalModel
        with self.Session.begin() as session:
            session.execute(delete(model).where(model.tenant_id == tenant_id, model.member_id == member_id))
