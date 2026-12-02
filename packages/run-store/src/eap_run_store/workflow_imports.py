"""Workflow imports (0058_workflow_imports, docs/workflows/import.md): one row per import, written in the transaction
that creates its drafts. Every read filters by tenant. The imported file is never stored."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Index, PrimaryKeyConstraint, String, insert, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Mapped, mapped_column, sessionmaker

from eap_run_store.store import Base

MAX_LIMIT = 100


class WorkflowImportModel(Base):
    __tablename__ = "workflow_imports"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "id", name="workflow_imports_pkey"),
        CheckConstraint("format IN ('n8n', 'dify')", name="ck_workflow_imports_format"),
        Index("ix_workflow_imports_tenant_created", "tenant_id", "created_at"),
    )

    tenant_id: Mapped[str] = mapped_column(String)
    id: Mapped[str] = mapped_column(String)
    format: Mapped[str] = mapped_column(String, nullable=False)
    sha256: Mapped[str] = mapped_column(String, nullable=False)
    file_name: Mapped[str] = mapped_column(String, nullable=False)
    source_url: Mapped[str | None] = mapped_column(String, nullable=True)
    attested_by: Mapped[str] = mapped_column(String, nullable=False)
    workflow_ids: Mapped[list] = mapped_column(JSONB, nullable=False)
    agent_ids: Mapped[list] = mapped_column(JSONB, nullable=False)
    report: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))


@dataclass(frozen=True)
class NewWorkflowImport:
    tenant_id: str
    format: str
    sha256: str
    file_name: str
    source_url: str | None
    attested_by: str
    workflow_ids: list[str]
    agent_ids: list[str]
    report: dict[str, Any]


class WorkflowImportDraftModel(Base):
    """0062: what an import wrote for one workflow, apart from its record (which holds no text of the file)."""

    __tablename__ = "workflow_import_drafts"
    __table_args__ = (PrimaryKeyConstraint("tenant_id", "workflow_id", name="workflow_import_drafts_pkey"),)

    tenant_id: Mapped[str] = mapped_column(String)
    workflow_id: Mapped[str] = mapped_column(String)
    import_id: Mapped[str] = mapped_column(String, nullable=False)
    original_spec: Mapped[dict] = mapped_column(JSONB, nullable=False)
    open_parameters: Mapped[dict] = mapped_column(JSONB, nullable=False)


def add_import_draft(
    conn: Connection, tenant_id: str, import_id: str, workflow_id: str, original_spec: dict[str, Any],
    open_parameters: dict[str, Any],
) -> None:
    """In the import's transaction: one created workflow's draft as written and its open items' parameters."""
    conn.execute(insert(WorkflowImportDraftModel).values(
        tenant_id=tenant_id, workflow_id=workflow_id, import_id=import_id, original_spec=original_spec,
        open_parameters=open_parameters))


def add_import(conn: Connection, row: NewWorkflowImport) -> str:
    """Add the row in the caller's transaction (so it commits, or not, with the drafts it records); its id."""
    import_id = str(uuid.uuid4())
    conn.execute(insert(WorkflowImportModel).values(id=import_id, **row.__dict__))
    return import_id


def _record(model: WorkflowImportModel) -> dict[str, Any]:
    return {c.name: getattr(model, c.name) for c in WorkflowImportModel.__table__.columns if c.name != "tenant_id"}


class WorkflowImportStore:
    def __init__(self, engine: Engine) -> None:
        self.Session = sessionmaker(bind=engine)

    def list(self, tenant_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """The tenant's imports, newest first."""
        stmt = (
            select(WorkflowImportModel).where(WorkflowImportModel.tenant_id == tenant_id)
            .order_by(WorkflowImportModel.created_at.desc(), WorkflowImportModel.id.desc())
            .limit(max(1, min(limit, MAX_LIMIT)))
        )
        with self.Session() as db:
            return [_record(m) for m in db.scalars(stmt)]

    def get(self, tenant_id: str, import_id: str) -> dict[str, Any] | None:
        with self.Session() as db:
            found = db.get(WorkflowImportModel, (tenant_id, import_id))
            return None if found is None else _record(found)

    def draft_of(self, tenant_id: str, workflow_id: str) -> dict[str, Any] | None:
        """`{original_spec, open_parameters}` of a workflow an import created since 0062; else None."""
        with self.Session() as db:
            found = db.get(WorkflowImportDraftModel, (tenant_id, workflow_id))
            return None if found is None else {
                "original_spec": found.original_spec, "open_parameters": found.open_parameters}

    def for_workflow(self, tenant_id: str, workflow_id: str) -> dict[str, Any] | None:
        """The import that created a workflow; None for any other workflow."""
        stmt = (
            select(WorkflowImportModel).where(
                WorkflowImportModel.tenant_id == tenant_id,
                WorkflowImportModel.workflow_ids.contains([workflow_id]))
            .order_by(WorkflowImportModel.created_at.desc()).limit(1)
        )
        with self.Session() as db:
            found = db.scalars(stmt).first()
            return None if found is None else _record(found)


__all__ = [
    "MAX_LIMIT", "NewWorkflowImport", "WorkflowImportDraftModel", "WorkflowImportModel", "WorkflowImportStore",
    "add_import", "add_import_draft",
]
