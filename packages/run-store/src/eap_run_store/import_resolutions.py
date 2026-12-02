"""The Architect's resolutions of an import's open items (0062_import_resolutions, docs/workflows/import.md). Every
read and write filters by tenant."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column, sessionmaker

from eap_run_store.store import Base

RUNNING = "running"


class ImportResolutionModel(Base):
    __tablename__ = "workflow_import_resolutions"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "id", name="workflow_import_resolutions_pkey"),
        CheckConstraint("status IN ('running', 'completed', 'failed')", name="ck_workflow_import_resolutions_status"),
        Index("ix_workflow_import_resolutions_workflow", "tenant_id", "workflow_id", "created_at"),
        Index("uq_workflow_import_resolutions_run", "tenant_id", "run_id", unique=True),
        Index("uq_workflow_import_resolutions_running", "tenant_id", "workflow_id", unique=True,
              postgresql_where=text("status = 'running'")),
    )

    tenant_id: Mapped[str] = mapped_column(String)
    id: Mapped[str] = mapped_column(String)
    import_id: Mapped[str] = mapped_column(String, nullable=False)
    workflow_id: Mapped[str] = mapped_column(String, nullable=False)
    workflow_slug: Mapped[str] = mapped_column(String, nullable=False)
    run_id: Mapped[str] = mapped_column(String, nullable=False)
    requested_by: Mapped[str] = mapped_column(String, nullable=False)
    complete: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    items: Mapped[list] = mapped_column(JSONB, nullable=False)
    baseline_spec: Mapped[dict] = mapped_column(JSONB, nullable=False)
    baseline_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    saved_spec: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    result: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


@dataclass(frozen=True)
class NewImportResolution:
    tenant_id: str
    import_id: str
    workflow_id: str
    workflow_slug: str
    run_id: str
    requested_by: str
    complete: bool
    items: list[dict[str, Any]]
    baseline_spec: dict[str, Any]
    baseline_revision: int


class ResolutionRunning(Exception):
    """The workflow already has a running resolution."""


def _record(model: ImportResolutionModel) -> dict[str, Any]:
    return {c.name: getattr(model, c.name) for c in ImportResolutionModel.__table__.columns if c.name != "tenant_id"}


class ImportResolutionStore:
    def __init__(self, engine: Engine) -> None:
        self.Session = sessionmaker(bind=engine)

    def create(self, row: NewImportResolution) -> dict[str, Any]:
        resolution_id = str(uuid.uuid4())
        try:
            with self.Session.begin() as db:
                db.execute(insert(ImportResolutionModel).values(id=resolution_id, status=RUNNING, **row.__dict__))
        except IntegrityError:
            raise ResolutionRunning(row.workflow_id) from None
        found = self.get(row.tenant_id, resolution_id)
        assert found is not None
        return found

    def get(self, tenant_id: str, resolution_id: str) -> dict[str, Any] | None:
        with self.Session() as db:
            found = db.get(ImportResolutionModel, (tenant_id, resolution_id))
            return None if found is None else _record(found)

    def latest(self, tenant_id: str, workflow_id: str) -> dict[str, Any] | None:
        stmt = (
            select(ImportResolutionModel)
            .where(ImportResolutionModel.tenant_id == tenant_id, ImportResolutionModel.workflow_id == workflow_id)
            .order_by(ImportResolutionModel.created_at.desc(), ImportResolutionModel.id.desc()).limit(1)
        )
        with self.Session() as db:
            found = db.scalars(stmt).first()
            return None if found is None else _record(found)

    def for_run(self, tenant_id: str, run_id: str) -> dict[str, Any] | None:
        stmt = select(ImportResolutionModel).where(
            ImportResolutionModel.tenant_id == tenant_id, ImportResolutionModel.run_id == run_id)
        with self.Session() as db:
            found = db.scalars(stmt).first()
            return None if found is None else _record(found)

    def mark_saved(self, tenant_id: str, run_id: str, spec: dict[str, Any]) -> None:
        """The draft the run is writing, so that its next save (or a replay of this one) is told apart from a person's
        edit."""
        with self.Session.begin() as db:
            db.execute(update(ImportResolutionModel).where(
                ImportResolutionModel.tenant_id == tenant_id, ImportResolutionModel.run_id == run_id,
            ).values(saved_spec=spec))

    def finish(self, tenant_id: str, resolution_id: str, status: str, result: dict[str, Any]) -> bool:
        """Record the result of a running resolution; False when another caller already did."""
        with self.Session.begin() as db:
            found = db.execute(update(ImportResolutionModel).where(
                ImportResolutionModel.tenant_id == tenant_id, ImportResolutionModel.id == resolution_id,
                ImportResolutionModel.status == RUNNING,
            ).values(status=status, result=result, finished_at=func.now()))
            return found.rowcount == 1


__all__ = ["ImportResolutionModel", "ImportResolutionStore", "NewImportResolution", "ResolutionRunning", "RUNNING"]
