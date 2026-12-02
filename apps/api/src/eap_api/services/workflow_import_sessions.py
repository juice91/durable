"""The sessions of workflow import previews: the file's literal secrets, sealed, for the person who read it, until they
create the drafts or `SESSION_TTL` passes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta

from sqlalchemy.engine import Connection

from eap_api.services.errors import InvalidInput
from eap_run_store import WorkflowImportSessionStore, consume_import_session
from eap_secrets import Keyring, SecretsError, load_keyring

SESSION_TTL = timedelta(minutes=15)


def session_expired() -> InvalidInput:
    return InvalidInput(
        "The preview of this file has expired. Choose the file again.", code="import_session_expired")


class ImportSessions:
    def __init__(self, store: WorkflowImportSessionStore, keyring: Callable[[], Keyring] = load_keyring) -> None:
        self._store, self._keyring = store, keyring

    def open(
        self, tenant_id: str, subject: str, sha256: str, values: Mapping[str, str]
    ) -> tuple[str, datetime] | None:
        """`(session id, expires at)`; None without the platform key (nothing is kept)."""
        try:
            ring = self._keyring()
        except SecretsError:
            return None
        self._store.purge_expired()
        return self._store.create(ring, tenant_id, subject, sha256, values, SESSION_TTL)

    def values(self, tenant_id: str, session_id: str, subject: str, sha256: str) -> dict[str, str] | None:
        try:
            return self._store.values(self._keyring(), tenant_id, session_id, subject, sha256)
        except SecretsError:  # the key is unset or no longer opens it: as good as expired
            return None

    def end_in(self, conn: Connection, tenant_id: str, session_id: str, subject: str) -> bool:
        """Delete the session in the caller's transaction; False when it was no longer live."""
        return consume_import_session(conn, tenant_id, session_id, subject)

    def purge_expired(self) -> int:
        return self._store.purge_expired()
