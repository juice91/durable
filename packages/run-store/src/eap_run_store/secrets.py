"""Tenant secrets (0027_tenant_secrets): encrypted values agents reference as `secret:<name>`.

Values are write-only: `names` never returns one, only `resolve` decrypts, and it is called by the
worker right before a value is used (and by tests). Ciphertext is AES-GCM under the platform key with
`tenant_secret_context(tenant, name)` as associated data, so a row copied to another tenant or name
fails to decrypt. Nothing here logs, formats or raises with a value."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint, DateTime, LargeBinary, PrimaryKeyConstraint, String, Text, bindparam, delete, func, select, text, update
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapped, mapped_column, sessionmaker

from eap_schemas.secrets import SECRET_NAME_PATTERN, SECRET_VALUE_MAX_CHARS, is_secret_name, normalize_secret_tags
from eap_secrets import Keyring, tenant_secret_context

from eap_run_store.store import Base


class TenantSecretModel(Base):
    __tablename__ = "tenant_secrets"

    tenant_id: Mapped[str] = mapped_column("tenant_id", String, nullable=False)
    name: Mapped[str] = mapped_column("name", String, nullable=False)
    ciphertext: Mapped[bytes] = mapped_column("ciphertext", LargeBinary, nullable=False)
    key_id: Mapped[str] = mapped_column("key_id", String, nullable=False)
    created_by: Mapped[str] = mapped_column("created_by", String, nullable=False)
    # 0059: labels for finding secrets; written by a person, never derived from the value.
    tags: Mapped[list[str]] = mapped_column(
        "tags", ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    created_at: Mapped[datetime] = mapped_column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        "updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "name", name="tenant_secrets_pkey"),
        CheckConstraint(f"name ~ '{SECRET_NAME_PATTERN}'", name="ck_tenant_secrets_name"),
    )


class SecretStore:
    """Per-tenant secret values. Every method is scoped by `tenant_id`."""

    def __init__(self, engine: Any, ring: Keyring | None) -> None:
        """`ring` may be None for callers that only list or delete names (put and resolve then fail)."""
        self.engine = engine
        self.ring = ring
        self.Session = sessionmaker(bind=engine)

    def _sealed_row(self, tenant_id: str, name: str, value: str) -> dict[str, Any]:
        """The encrypted columns of a secret (ValueError as `put`; the message never contains the value)."""
        if not is_secret_name(name):
            raise ValueError("invalid secret name")
        if not isinstance(value, str) or not 1 <= len(value) <= SECRET_VALUE_MAX_CHARS:
            raise ValueError(f"secret value must be 1 to {SECRET_VALUE_MAX_CHARS} characters")
        if self.ring is None:
            raise RuntimeError("no keyring")
        sealed = self.ring.encrypt(value, context=tenant_secret_context(tenant_id, name))
        return {"ciphertext": sealed.ciphertext, "key_id": sealed.key_id}

    def exists_in(self, conn: Connection, tenant_id: str, name: str) -> bool:
        """Whether the secret exists, locked against deletion until the caller's transaction ends."""
        stmt = select(TenantSecretModel.name).where(
            TenantSecretModel.tenant_id == tenant_id, TenantSecretModel.name == name
        ).with_for_update(read=True)
        return conn.execute(stmt).first() is not None

    def put(
        self, tenant_id: str, name: str, value: str, created_by: str, tags: Sequence[str] | None = None
    ) -> tuple[list[str], list[str]]:
        """Store or replace a secret and return its tags `(before, after)` (before is empty for a new one). `tags`
        None keeps what is there. ValueError for a bad name, tag, or an empty or over-long value; the message never
        contains the value."""
        sealed = self._sealed_row(tenant_id, name, value)
        wanted = None if tags is None else normalize_secret_tags(tags)
        stmt = pg_insert(TenantSecretModel).values(
            **sealed, tenant_id=tenant_id, name=name, created_by=created_by, tags=wanted or [],
        )
        replaced = {**sealed, "updated_at": func.now()}
        if wanted is not None:
            replaced["tags"] = wanted
        stmt = stmt.on_conflict_do_update(index_elements=["tenant_id", "name"], set_=replaced)
        with self.Session.begin() as db:
            before = self._locked_tags(db, tenant_id, name) or []
            db.execute(stmt)
        return before, before if wanted is None else wanted

    def add_in(self, conn: Connection, tenant_id: str, name: str, value: str, created_by: str) -> bool:
        """Store a NEW secret in the caller's transaction; False, changing nothing, when the name is taken."""
        stmt = pg_insert(TenantSecretModel).values(
            **self._sealed_row(tenant_id, name, value), tenant_id=tenant_id, name=name, created_by=created_by
        ).on_conflict_do_nothing(index_elements=["tenant_id", "name"])
        return conn.execute(stmt.returning(TenantSecretModel.name)).first() is not None

    @staticmethod
    def _locked_tags(db: Any, tenant_id: str, name: str) -> list[str] | None:
        """The tags of an existing secret, its row locked until the transaction ends; None when there is none."""
        found = db.execute(
            select(TenantSecretModel.tags)
            .where(TenantSecretModel.tenant_id == tenant_id, TenantSecretModel.name == name)
            .with_for_update()
        ).first()
        return None if found is None else list(found[0])

    def set_tags(self, tenant_id: str, name: str, tags: Sequence[str]) -> tuple[list[str], list[str]] | None:
        """Replace the secret's tags and return `(before, after)`; None when this tenant has no such secret.
        `updated_at` keeps saying when the value changed. Needs no keyring."""
        wanted = normalize_secret_tags(tags)
        with self.Session.begin() as db:
            before = self._locked_tags(db, tenant_id, name)
            if before is None:
                return None
            db.execute(self._tag_update(tenant_id, [name], wanted))
        return before, wanted

    def set_tags_in(self, conn: Connection, tenant_id: str, names: Sequence[str], tags: Sequence[str]) -> None:
        """Replace the tags of the named secrets in the caller's transaction (those this tenant has)."""
        conn.execute(self._tag_update(tenant_id, names, normalize_secret_tags(tags)))

    @staticmethod
    def _tag_update(tenant_id: str, names: Sequence[str], tags: list[str]) -> Any:
        return (
            update(TenantSecretModel)
            .where(TenantSecretModel.tenant_id == tenant_id, TenantSecretModel.name.in_(list(names)))
            .values(tags=tags)
        )

    def names(self, tenant_id: str, tags: Sequence[str] = ()) -> list[dict[str, Any]]:
        """`[{name, tags, created_at, updated_at}]` by name, never a value; `tags` keeps the secrets that carry all
        of them."""
        query = select(
            TenantSecretModel.name, TenantSecretModel.tags, TenantSecretModel.created_at, TenantSecretModel.updated_at
        ).where(TenantSecretModel.tenant_id == tenant_id)
        if tags:
            query = query.where(TenantSecretModel.tags.contains(list(tags)))
        with self.Session() as db:
            rows = db.execute(query.order_by(TenantSecretModel.name)).all()
        return [{"name": n, "tags": list(t), "created_at": c, "updated_at": u} for n, t, c, u in rows]

    def meta(self, tenant_id: str, name: str) -> dict[str, Any] | None:
        """`{created_at, updated_at, created_by, tags}` of one secret (never a value), None when this tenant has none.
        `created_by` is whoever stored it first: a later replace keeps it."""
        with self.Session() as db:
            row = db.execute(
                select(
                    TenantSecretModel.created_at, TenantSecretModel.updated_at, TenantSecretModel.created_by,
                    TenantSecretModel.tags,
                ).where(TenantSecretModel.tenant_id == tenant_id, TenantSecretModel.name == name)
            ).first()
        if row is None:
            return None
        return {"created_at": row[0], "updated_at": row[1], "created_by": row[2], "tags": list(row[3])}

    def delete(self, tenant_id: str, name: str) -> bool:
        """True when a secret was removed."""
        with self.Session.begin() as db:
            result = db.execute(
                delete(TenantSecretModel).where(TenantSecretModel.tenant_id == tenant_id, TenantSecretModel.name == name)
            )
        return result.rowcount > 0

    def reserved(self, tenant_id: str, names: Iterable[str]) -> set[str]:
        """Which of `names` the platform keeps for itself: the client secret of a registered OAuth client
        (connected accounts). Nothing but the token broker reads those (`resolve_reserved`)."""
        wanted = sorted(set(names))
        if not wanted:
            return set()
        with self.Session() as db:
            found = db.execute(
                text(
                    "SELECT client_secret_ref FROM integration_oauth_clients"
                    " WHERE tenant_id = :t AND client_secret_ref IN :refs"
                ).bindparams(bindparam("refs", expanding=True)),
                {"t": tenant_id, "refs": [f"secret:{n}" for n in wanted]},
            ).scalars().all()
        return {ref.removeprefix("secret:") for ref in found}

    def connections_naming(self, tenant_id: str, names: Iterable[str]) -> dict[str, list[str]]:
        """`{secret name: [connection name]}` for those of `names` that a connection of the tenant refers to."""
        wanted = sorted(set(names))
        if not wanted:
            return {}
        with self.Session() as db:
            rows = db.execute(
                text(
                    "SELECT refs.value, c.name FROM settings_connections c, jsonb_each_text(c.credential_refs) AS refs"
                    " WHERE c.tenant_id = :t AND refs.value IN :refs ORDER BY 1, 2"
                ).bindparams(bindparam("refs", expanding=True)),
                {"t": tenant_id, "refs": [f"secret:{n}" for n in wanted]},
            ).all()
        found: dict[str, list[str]] = {}
        for ref, connection in rows:
            found.setdefault(ref.removeprefix("secret:"), []).append(connection)
        return found

    def resolve(self, tenant_id: str, name: str) -> str | None:
        """The decrypted value, or None when this tenant has no such secret or the platform reserves it
        (`reserved`): a header, a tool argument or an agent can never read a reserved one."""
        if self.reserved(tenant_id, [name]):
            return None
        return self.resolve_reserved(tenant_id, name)

    def resolve_reserved(self, tenant_id: str, name: str) -> str | None:
        """The decrypted value whatever reserves it: for the platform component the name is reserved for."""
        with self.Session() as db:
            row = db.execute(
                select(TenantSecretModel.ciphertext, TenantSecretModel.key_id)
                .where(TenantSecretModel.tenant_id == tenant_id, TenantSecretModel.name == name)
            ).first()
        if row is None:
            return None
        if self.ring is None:
            raise RuntimeError("no keyring")
        return self.ring.decrypt(bytes(row[0]), row[1], context=tenant_secret_context(tenant_id, name))


__all__ = ["SecretStore", "TenantSecretModel"]
