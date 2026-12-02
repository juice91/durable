"""Workflow import preview sessions (0060_workflow_import_sessions, docs/workflows/import.md): the literal secrets a
preview found, sealed under the platform key (the associated data binds a row to its tenant and id), for the one person
who read the file, until they create the drafts or the session expires. The database's clock decides expiry. Nothing
here logs, formats or raises with a value."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import DateTime, Index, LargeBinary, PrimaryKeyConstraint, String, delete, func, insert, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Mapped, mapped_column, sessionmaker

from eap_run_store.store import Base
from eap_secrets import Keyring, workflow_import_session_context


class WorkflowImportSessionModel(Base):
    __tablename__ = "workflow_import_sessions"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "id", name="workflow_import_sessions_pkey"),
        Index("ix_workflow_import_sessions_expires", "expires_at"),
    )

    tenant_id: Mapped[str] = mapped_column(String)
    id: Mapped[str] = mapped_column(String)
    subject: Mapped[str] = mapped_column(String, nullable=False)
    sha256: Mapped[str] = mapped_column(String, nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_id: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


_Row = WorkflowImportSessionModel


def consume_import_session(conn: Connection, tenant_id: str, session_id: str, subject: str) -> bool:
    """Delete the person's session in the caller's transaction; False when it is gone, expired or not theirs."""
    found = conn.execute(delete(_Row).where(
        _Row.tenant_id == tenant_id, _Row.id == session_id, _Row.subject == subject, _Row.expires_at > func.now()))
    return found.rowcount == 1


class WorkflowImportSessionStore:
    def __init__(self, engine: Engine) -> None:
        self.Session = sessionmaker(bind=engine)

    def create(
        self, ring: Keyring, tenant_id: str, subject: str, sha256: str, values: Mapping[str, str], ttl: timedelta
    ) -> tuple[str, datetime]:
        """A new session, replacing the person's earlier one for this file: `(id, expires at)`."""
        session_id = str(uuid.uuid4())
        sealed = ring.encrypt(json.dumps(dict(values)), context=workflow_import_session_context(tenant_id, session_id))
        with self.Session.begin() as db:
            db.execute(delete(_Row).where(
                _Row.tenant_id == tenant_id, _Row.subject == subject, _Row.sha256 == sha256))
            expires = db.execute(insert(_Row).values(
                tenant_id=tenant_id, id=session_id, subject=subject, sha256=sha256, ciphertext=sealed.ciphertext,
                key_id=sealed.key_id, expires_at=func.now() + ttl,
            ).returning(_Row.expires_at)).scalar_one()
        return session_id, expires

    def values(
        self, ring: Keyring, tenant_id: str, session_id: str, subject: str, sha256: str
    ) -> dict[str, Any] | None:
        """The values of the person's live session for this file, or None."""
        with self.Session() as db:
            row = db.execute(select(_Row.ciphertext, _Row.key_id).where(
                _Row.tenant_id == tenant_id, _Row.id == session_id, _Row.subject == subject, _Row.sha256 == sha256,
                _Row.expires_at > func.now(),
            )).first()
        if row is None:
            return None
        context = workflow_import_session_context(tenant_id, session_id)
        return json.loads(ring.decrypt(bytes(row[0]), row[1], context=context))

    def purge_expired(self) -> int:
        """Delete every expired session, whatever its tenant (maintenance); how many."""
        with self.Session.begin() as db:
            return db.execute(delete(_Row).where(_Row.expires_at <= func.now())).rowcount


__all__ = ["WorkflowImportSessionModel", "WorkflowImportSessionStore", "consume_import_session"]
