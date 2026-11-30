"""Connected accounts (0057_connected_accounts, docs/design/connected-accounts.md section 3): a tenant's OAuth clients
and apps, each person's accounts and app connections, and the connect flows.

Plain, tenant-scoped storage. Credentials, account addresses, PKCE verifiers and authorization codes are sealed under
the platform key with `connected_account_context(tenant, row id, field)`, so a ciphertext opens only in its own row and
field; they are opened only where a caller needs the value. Nothing here logs one, and no dataclass shows one in its
repr.

`ConnectedAccountStore` is also the token broker's storage (`eap_connected_accounts.AccountStore`)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    PrimaryKeyConstraint,
    String,
    UniqueConstraint,
    delete,
    func,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column, sessionmaker

from eap_connected_accounts import AccountSnapshot, ClientCredentials
from eap_schemas.secrets import is_secret_ref
from eap_secrets import DecryptionFailed, Keyring, SealedSecret, connected_account_context

from eap_run_store.revisions import check_expected
from eap_run_store.secrets import SecretStore
from eap_run_store.store import Base

APP_KINDS = ("oauth", "personal_key", "none")
BOT_ACCESS = ("admin", "any_owner")
ACCOUNT_STATUSES = ("active", "needs_reauth", "revoking", "revoked")
APP_KIND_CHECK = "kind IN ('oauth', 'personal_key', 'none')"
BOT_ACCESS_CHECK = "bot_access IN ('admin', 'any_owner')"
ACCOUNT_STATUS_CHECK = "status IN ('active', 'needs_reauth', 'revoking', 'revoked')"
CLIENT_CHANGED = "client_changed"


def _ts(name: str, *, default: bool = True, nullable: bool = False) -> Any:
    return mapped_column(
        name, DateTime(timezone=True), nullable=nullable, server_default=text("now()") if default else None
    )


class OAuthClientModel(Base):
    __tablename__ = "integration_oauth_clients"

    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    provider: Mapped[str] = mapped_column(String, nullable=False)
    client_id: Mapped[str] = mapped_column(String, nullable=False)
    client_secret_ref: Mapped[str] = mapped_column(String, nullable=False)
    capabilities: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    broken_code: Mapped[str | None] = mapped_column(String, nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = _ts("created_at")
    updated_at: Mapped[datetime] = _ts("updated_at")

    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "provider", name="integration_oauth_clients_pkey"),
        Index("ix_integration_oauth_clients_secret", "tenant_id", "client_secret_ref"),
    )


class IntegrationAppModel(Base):
    __tablename__ = "integration_apps"

    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    id: Mapped[str] = mapped_column(String, nullable=False)
    slug: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    summary: Mapped[str] = mapped_column(String, nullable=False, server_default=text("''"))
    kind: Mapped[str] = mapped_column(String, nullable=False)
    provider: Mapped[str | None] = mapped_column(String, nullable=True)
    capabilities: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    directory_id: Mapped[str | None] = mapped_column(String, nullable=True)
    bot_access: Mapped[str] = mapped_column(String, nullable=False, server_default=text("'admin'"))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = _ts("created_at")
    updated_at: Mapped[datetime] = _ts("updated_at")

    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "id", name="integration_apps_pkey"),
        UniqueConstraint("tenant_id", "slug", name="uq_integration_apps_tenant_slug"),
        CheckConstraint(APP_KIND_CHECK, name="ck_integration_apps_kind"),
        CheckConstraint(BOT_ACCESS_CHECK, name="ck_integration_apps_bot_access"),
    )


class ConnectedAccountModel(Base):
    __tablename__ = "connected_accounts"

    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    id: Mapped[str] = mapped_column(String, nullable=False)
    subject: Mapped[str] = mapped_column(String, nullable=False)
    provider: Mapped[str] = mapped_column(String, nullable=False)
    provider_account_id: Mapped[str] = mapped_column(String, nullable=False)
    address_sealed: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    address_key_id: Mapped[str | None] = mapped_column(String, nullable=True)
    credential_sealed: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    credential_key_id: Mapped[str | None] = mapped_column(String, nullable=True)
    granted_scopes: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    status: Mapped[str] = mapped_column(String, nullable=False, server_default=text("'active'"))
    status_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    refresh_lease_until: Mapped[datetime | None] = _ts("refresh_lease_until", default=False, nullable=True)
    revoke_requested_at: Mapped[datetime | None] = _ts("revoke_requested_at", default=False, nullable=True)
    not_member_since: Mapped[datetime | None] = _ts("not_member_since", default=False, nullable=True)
    connected_at: Mapped[datetime] = _ts("connected_at")
    updated_at: Mapped[datetime] = _ts("updated_at")
    last_used_at: Mapped[datetime | None] = _ts("last_used_at", default=False, nullable=True)
    revoked_at: Mapped[datetime | None] = _ts("revoked_at", default=False, nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "id", name="connected_accounts_pkey"),
        UniqueConstraint(
            "tenant_id", "subject", "provider", "provider_account_id", name="uq_connected_accounts_person_account"
        ),
        CheckConstraint(ACCOUNT_STATUS_CHECK, name="ck_connected_accounts_status"),
        Index("ix_connected_accounts_revoking", "status", postgresql_where=text("status = 'revoking'")),
    )


class AppConnectionModel(Base):
    __tablename__ = "app_connections"

    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    subject: Mapped[str] = mapped_column(String, nullable=False)
    app_id: Mapped[str] = mapped_column(String, nullable=False)
    account_id: Mapped[str] = mapped_column(String, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    connected_at: Mapped[datetime] = _ts("connected_at")

    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "subject", "app_id", "account_id", name="app_connections_pkey"),
        ForeignKeyConstraint(
            ["tenant_id", "app_id"], ["integration_apps.tenant_id", "integration_apps.id"],
            name="fk_app_connections_app", ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "account_id"], ["connected_accounts.tenant_id", "connected_accounts.id"],
            name="fk_app_connections_account", ondelete="CASCADE",
        ),
        Index(
            "uq_app_connections_default", "tenant_id", "subject", "app_id", unique=True,
            postgresql_where=text("is_default"),
        ),
        Index("ix_app_connections_account", "tenant_id", "account_id"),
    )


class OAuthFlowModel(Base):
    __tablename__ = "oauth_flows"

    id: Mapped[str] = mapped_column(String, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    subject: Mapped[str] = mapped_column(String, nullable=False)
    app_id: Mapped[str] = mapped_column(String, nullable=False)
    provider: Mapped[str] = mapped_column(String, nullable=False)
    state_hash: Mapped[str] = mapped_column(String, nullable=False)
    ticket_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    verifier_sealed: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    verifier_key_id: Mapped[str] = mapped_column(String, nullable=False)
    code_sealed: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    code_key_id: Mapped[str | None] = mapped_column(String, nullable=True)
    scopes: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    return_to: Mapped[str] = mapped_column(String, nullable=False)
    account_id: Mapped[str | None] = mapped_column(String, nullable=True)
    another_account: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = _ts("created_at")
    expires_at: Mapped[datetime] = _ts("expires_at", default=False)
    callback_at: Mapped[datetime | None] = _ts("callback_at", default=False, nullable=True)
    completed_at: Mapped[datetime | None] = _ts("completed_at", default=False, nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("id", name="oauth_flows_pkey"),
        UniqueConstraint("state_hash", name="uq_oauth_flows_state"),
        ForeignKeyConstraint(
            ["tenant_id", "app_id"], ["integration_apps.tenant_id", "integration_apps.id"],
            name="fk_oauth_flows_app", ondelete="CASCADE",
        ),
        Index("ix_oauth_flows_expires", "expires_at"),
    )


# ---------------------------------------------------------------------------------------------------- records


@dataclass(frozen=True)
class OAuthClientRecord:
    provider: str
    client_id: str
    client_secret_ref: str
    capabilities: list[str]
    broken_code: str | None
    revision: int
    updated_at: datetime


@dataclass(frozen=True)
class AppRecord:
    id: str
    slug: str
    title: str
    summary: str
    kind: str
    provider: str | None
    capabilities: list[str]
    directory_id: str | None
    bot_access: str
    enabled: bool
    revision: int


@dataclass(frozen=True)
class AccountRecord:
    """An account without its credential. `address` is personal data: only its owner is answered it."""

    id: str
    subject: str = field(repr=False)
    provider: str
    provider_account_id: str = field(repr=False)
    status: str
    status_reason: str | None
    granted_scopes: list[str]
    connected_at: datetime
    last_used_at: datetime | None
    address: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ConnectionRecord:
    app_id: str
    is_default: bool
    connected_at: datetime
    account: AccountRecord


@dataclass(frozen=True)
class FlowRecord:
    id: str
    tenant_id: str
    subject: str = field(repr=False)
    app_id: str
    provider: str
    return_to: str
    account_id: str | None
    another_account: bool
    scopes: list[str]
    expires_at: datetime
    ticket_hash: str | None = field(default=None, repr=False)
    verifier: str | None = field(default=None, repr=False)
    code: str | None = field(default=None, repr=False)


class AppConflict(Exception):
    """The tenant already has an app with this slug."""


class AccountRevoking(Exception):
    """The account is still being disconnected: its old grant must end before a new one is kept."""


class AppGone(Exception):
    """The app was removed meanwhile; nothing was written."""


class ClientIdChanged(Exception):
    """A new client id would orphan `accounts` refresh tokens; nothing was written."""

    def __init__(self, accounts: int) -> None:
        self.accounts = accounts
        super().__init__(accounts)


def _client(row: OAuthClientModel) -> OAuthClientRecord:
    return OAuthClientRecord(
        row.provider, row.client_id, row.client_secret_ref, list(row.capabilities), row.broken_code, row.revision,
        row.updated_at,
    )


def _app(row: IntegrationAppModel) -> AppRecord:
    return AppRecord(
        row.id, row.slug, row.title, row.summary, row.kind, row.provider, list(row.capabilities), row.directory_id,
        row.bot_access, row.enabled, row.revision,
    )


class ConnectedAccountStore:
    """Every method is scoped by tenant, except the maintenance reads, which say so."""

    def __init__(self, engine: Engine, ring: Keyring | None) -> None:
        """`ring` may be None for a caller that opens and seals nothing (listing apps)."""
        self.engine = engine
        self.ring = ring
        self.Session = sessionmaker(bind=engine, expire_on_commit=False)

    # -- sealing ----------------------------------------------------------------------------------------------------

    def _seal(self, tenant_id: str, row_id: str, name: str, value: str) -> SealedSecret:
        if self.ring is None:
            raise RuntimeError("no keyring")
        return self.ring.encrypt(value, context=connected_account_context(tenant_id, row_id, name))

    def _open(self, tenant_id: str, row_id: str, name: str, sealed: Any, key_id: str | None) -> str | None:
        if sealed is None or key_id is None:
            return None
        if self.ring is None:
            raise RuntimeError("no keyring")
        return self.ring.decrypt(bytes(sealed), key_id, context=connected_account_context(tenant_id, row_id, name))

    # -- OAuth clients ----------------------------------------------------------------------------------------------

    def get_client(self, tenant_id: str, provider: str) -> OAuthClientRecord | None:
        with self.Session() as db:
            row = db.get(OAuthClientModel, (tenant_id, provider))
            return None if row is None else _client(row)

    def list_clients(self, tenant_id: str) -> list[OAuthClientRecord]:
        with self.Session() as db:
            rows = db.scalars(
                select(OAuthClientModel).where(OAuthClientModel.tenant_id == tenant_id)
                .order_by(OAuthClientModel.provider)
            ).all()
            return [_client(r) for r in rows]

    def put_client(
        self, tenant_id: str, provider: str, client_id: str, client_secret_ref: str, capabilities: Sequence[str], *,
        confirm_new_client: bool, expected_revision: int | None = None,
    ) -> OAuthClientRecord:
        """Register or replace the tenant's client for a provider, clearing a broken mark. Another client id orphans
        every refresh token: ClientIdChanged unless confirmed, and then those accounts need the person again.
        RevisionMismatch for a stale `expected_revision`."""
        accounts = ConnectedAccountModel
        with self.Session.begin() as db:
            row = db.get(OAuthClientModel, (tenant_id, provider), with_for_update=True)
            if row is None:
                row = OAuthClientModel(
                    tenant_id=tenant_id, provider=provider, client_id=client_id, client_secret_ref=client_secret_ref,
                    capabilities=list(capabilities),
                )
                db.add(row)
            else:
                check_expected(row.revision, expected_revision)
                if row.client_id != client_id:
                    live = (accounts.tenant_id == tenant_id, accounts.provider == provider, accounts.status == "active")
                    count = db.scalar(select(func.count()).select_from(accounts).where(*live)) or 0
                    if count and not confirm_new_client:
                        raise ClientIdChanged(count)
                    db.execute(update(accounts).where(*live).values(
                        status="needs_reauth", status_reason=CLIENT_CHANGED, token_version=accounts.token_version + 1,
                        updated_at=func.now(),
                    ))
                row.client_id = client_id
                row.client_secret_ref = client_secret_ref
                row.capabilities = list(capabilities)
                row.broken_code = None
                row.revision += 1
                row.updated_at = func.now()
            db.flush()
            db.refresh(row)
            return _client(row)

    # -- apps -------------------------------------------------------------------------------------------------------

    def list_apps(self, tenant_id: str) -> list[AppRecord]:
        with self.Session() as db:
            rows = db.scalars(
                select(IntegrationAppModel).where(IntegrationAppModel.tenant_id == tenant_id)
                .order_by(func.lower(IntegrationAppModel.title), IntegrationAppModel.slug)
            ).all()
            return [_app(r) for r in rows]

    def _app_row(self, db: Session, tenant_id: str, slug: str, lock: bool = False) -> IntegrationAppModel | None:
        query = select(IntegrationAppModel).where(
            IntegrationAppModel.tenant_id == tenant_id, IntegrationAppModel.slug == slug
        )
        return db.scalar(query.with_for_update() if lock else query)

    def get_app(self, tenant_id: str, slug: str) -> AppRecord | None:
        with self.Session() as db:
            row = self._app_row(db, tenant_id, slug)
            return None if row is None else _app(row)

    def create_app(
        self, tenant_id: str, *, slug: str, title: str, summary: str, provider: str, capabilities: Sequence[str],
        directory_id: str | None, bot_access: str, kind: str = "oauth",
    ) -> AppRecord:
        row = IntegrationAppModel(
            tenant_id=tenant_id, id=str(uuid.uuid4()), slug=slug, title=title, summary=summary, kind=kind,
            provider=provider, capabilities=list(capabilities), directory_id=directory_id, bot_access=bot_access,
        )
        try:
            with self.Session.begin() as db:
                db.add(row)
                db.flush()
                db.refresh(row)
                return _app(row)
        except IntegrityError as exc:
            if "uq_integration_apps_tenant_slug" in str(exc.orig):
                raise AppConflict(slug) from None
            raise

    def update_app(
        self, tenant_id: str, slug: str, *, expected_revision: int | None = None, **changes: Any
    ) -> AppRecord | None:
        """Change `title`, `summary`, `capabilities`, `bot_access` or `enabled` (None: leave). None: no such app."""
        with self.Session.begin() as db:
            row = self._app_row(db, tenant_id, slug, lock=True)
            if row is None:
                return None
            check_expected(row.revision, expected_revision)
            for name in ("title", "summary", "capabilities", "bot_access", "enabled"):
                value = changes.get(name)
                if value is not None:
                    setattr(row, name, value)
            row.revision += 1
            row.updated_at = func.now()
            db.flush()
            db.refresh(row)
            return _app(row)

    def delete_app(self, tenant_id: str, slug: str) -> list[str] | None:
        """Remove the app, its connections and flows. The accounts no app uses any more (to disconnect), or None when
        there is no such app."""
        links = AppConnectionModel
        with self.Session.begin() as db:
            row = self._app_row(db, tenant_id, slug, lock=True)
            if row is None:
                return None
            used = set(db.scalars(select(links.account_id).where(links.tenant_id == tenant_id, links.app_id == row.id)))
            db.delete(row)
            db.flush()
            still = set(db.scalars(
                select(links.account_id).where(links.tenant_id == tenant_id, links.account_id.in_(used))
            )) if used else set()
            return sorted(used - still)

    # -- accounts and connections -----------------------------------------------------------------------------------

    def _account(self, row: ConnectedAccountModel, *, address: bool) -> AccountRecord:
        return AccountRecord(
            id=row.id, subject=row.subject, provider=row.provider, provider_account_id=row.provider_account_id,
            status=row.status, status_reason=row.status_reason, granted_scopes=list(row.granted_scopes),
            connected_at=row.connected_at, last_used_at=row.last_used_at,
            address=self._open(row.tenant_id, row.id, "address", row.address_sealed, row.address_key_id)
            if address else None,
        )

    def get_account(self, tenant_id: str, account_id: str, subject: str | None = None) -> AccountRecord | None:
        """The account, its address opened. With `subject`, only that person's."""
        with self.Session() as db:
            row = db.get(ConnectedAccountModel, (tenant_id, account_id))
            if row is None or (subject is not None and row.subject != subject):
                return None
            return self._account(row, address=self.ring is not None)

    def find_account(self, tenant_id: str, subject: str, provider: str, provider_account_id: str) -> str | None:
        model = ConnectedAccountModel
        with self.Session() as db:
            return db.scalar(select(model.id).where(
                model.tenant_id == tenant_id, model.subject == subject, model.provider == provider,
                model.provider_account_id == provider_account_id,
            ))

    def provider_accounts(self, tenant_id: str, subject: str, provider: str) -> list[AccountRecord]:
        """The person's usable or reconnectable accounts at a provider, newest connection first."""
        model = ConnectedAccountModel
        with self.Session() as db:
            rows = db.scalars(
                select(model).where(
                    model.tenant_id == tenant_id, model.subject == subject, model.provider == provider,
                    model.status.in_(("active", "needs_reauth")),
                ).order_by(model.connected_at.desc(), model.id)
            ).all()
            return [self._account(r, address=self.ring is not None) for r in rows]

    def holds_provider_account(self, tenant_id: str, provider: str, provider_account_id: str) -> bool:
        """Whether anybody of the tenant has a usable or reconnectable connection to this provider account."""
        model = ConnectedAccountModel
        with self.Session() as db:
            return db.scalar(select(model.id).where(
                model.tenant_id == tenant_id, model.provider == provider,
                model.provider_account_id == provider_account_id, model.status.in_(("active", "needs_reauth")),
            ).limit(1)) is not None

    @staticmethod
    def _lock_person(db: Session, tenant_id: str, subject: str) -> None:
        """One change of a person's connections at a time (their defaults). Taken before any row lock."""
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                   {"k": f"app_connections/{tenant_id}/{subject}"})

    def save_account(
        self, tenant_id: str, subject: str, provider: str, *, provider_account_id: str, address: str | None,
        refresh_token: str, scopes: Sequence[str], now: datetime, app_id: str | None = None,
    ) -> AccountRecord:
        """Create the person's account at the provider, or revive and replace it: a new token version, active. With
        `app_id` the app is connected to it in the same transaction, so a credential is never kept without the
        connection its person sees and can end. AccountRevoking while the account is still being disconnected;
        AppGone when the app no longer exists. Neither writes anything."""
        model = ConnectedAccountModel
        key = (
            model.tenant_id == tenant_id, model.subject == subject, model.provider == provider,
            model.provider_account_id == provider_account_id,
        )
        with self.Session.begin() as db:
            self._lock_person(db, tenant_id, subject)
            db.execute(
                pg_insert(model).values(
                    tenant_id=tenant_id, id=str(uuid.uuid4()), subject=subject, provider=provider,
                    provider_account_id=provider_account_id, status="revoked", token_version=0,
                ).on_conflict_do_nothing(constraint="uq_connected_accounts_person_account")
            )
            row = db.scalars(select(model).where(*key).with_for_update()).one()
            if row.status == "revoking":
                raise AccountRevoking()
            credential = self._seal(tenant_id, row.id, "credential", refresh_token)
            row.credential_sealed, row.credential_key_id = credential.ciphertext, credential.key_id
            if address is not None:
                sealed = self._seal(tenant_id, row.id, "address", address)
                row.address_sealed, row.address_key_id = sealed.ciphertext, sealed.key_id
            if row.status == "revoked":
                row.connected_at = now
            row.granted_scopes = list(scopes)
            row.status, row.status_reason = "active", None
            row.token_version += 1
            row.refresh_lease_until = row.revoke_requested_at = row.revoked_at = row.not_member_since = None
            row.updated_at = now
            db.flush()
            if app_id is not None:
                self._link(db, tenant_id, subject, app_id, row.id)
            return self._account(row, address=True)

    def link(self, tenant_id: str, subject: str, app_id: str, account_id: str) -> None:
        """Connect the app to the person's account; the first account of an app is its default."""
        with self.Session.begin() as db:
            self._lock_person(db, tenant_id, subject)
            self._link(db, tenant_id, subject, app_id, account_id)

    @staticmethod
    def _link(db: Session, tenant_id: str, subject: str, app_id: str, account_id: str) -> None:
        links = AppConnectionModel
        has_default = db.scalar(select(links.account_id).where(
            links.tenant_id == tenant_id, links.subject == subject, links.app_id == app_id, links.is_default,
        )) is not None
        try:
            db.execute(
                pg_insert(links).values(
                    tenant_id=tenant_id, subject=subject, app_id=app_id, account_id=account_id,
                    is_default=not has_default,
                ).on_conflict_do_nothing(constraint="app_connections_pkey")
            )
        except IntegrityError as exc:
            if "fk_app_connections_app" in str(exc.orig):
                raise AppGone() from None
            raise

    def connections(self, tenant_id: str, subject: str, app_id: str | None = None) -> list[ConnectionRecord]:
        """The person's connections (of one app), oldest first, each with its account and the address opened."""
        links, accounts = AppConnectionModel, ConnectedAccountModel
        query = (
            select(links, accounts)
            .join(accounts, (accounts.tenant_id == links.tenant_id) & (accounts.id == links.account_id))
            .where(links.tenant_id == tenant_id, links.subject == subject)
            .order_by(links.connected_at, links.account_id)
        )
        if app_id is not None:
            query = query.where(links.app_id == app_id)
        with self.Session() as db:
            return [
                ConnectionRecord(
                    link.app_id, link.is_default, link.connected_at,
                    self._account(account, address=self.ring is not None),
                )
                for link, account in db.execute(query).all()
            ]

    def apps_of_account(self, tenant_id: str, account_id: str) -> list[str]:
        """The ids of the apps connected to the account."""
        links = AppConnectionModel
        with self.Session() as db:
            return sorted(db.scalars(
                select(links.app_id).where(links.tenant_id == tenant_id, links.account_id == account_id)
            ))

    def set_default(self, tenant_id: str, subject: str, app_id: str, account_id: str) -> bool:
        links = AppConnectionModel
        mine = (links.tenant_id == tenant_id, links.subject == subject, links.app_id == app_id)
        with self.Session.begin() as db:
            self._lock_person(db, tenant_id, subject)
            if db.scalar(select(links.account_id).where(*mine, links.account_id == account_id)) is None:
                return False
            db.execute(update(links).where(*mine).values(is_default=False))
            db.execute(update(links).where(*mine, links.account_id == account_id).values(is_default=True))
            return True

    def account_ids_of(self, tenant_id: str, subject: str) -> list[str]:
        """Every account of the person that still holds a credential."""
        model = ConnectedAccountModel
        with self.Session() as db:
            return list(db.scalars(
                select(model.id).where(
                    model.tenant_id == tenant_id, model.subject == subject, model.status != "revoked"
                ).order_by(model.connected_at, model.id)
            ))

    # -- the broker's storage (eap_connected_accounts.AccountStore) ---------------------------------------------------

    def snapshot(self, tenant_id: str, account_id: str) -> AccountSnapshot | None:
        with self.Session() as db:
            row = db.get(ConnectedAccountModel, (tenant_id, account_id))
            if row is None:
                return None
            return AccountSnapshot(
                tenant_id, row.id, row.provider, row.status, row.token_version,
                self._open(tenant_id, row.id, "credential", row.credential_sealed, row.credential_key_id),
            )

    def client(self, tenant_id: str, provider: str) -> ClientCredentials | None:
        record = self.get_client(tenant_id, provider)
        if record is None:
            return None
        name = is_secret_ref(record.client_secret_ref)
        secret = None if name is None else SecretStore(self.engine, self.ring).resolve_reserved(tenant_id, name)
        return None if secret is None else ClientCredentials(record.client_id, secret)

    def _where_active(self, tenant_id: str, account_id: str, version: int) -> tuple[Any, ...]:
        model = ConnectedAccountModel
        return (
            model.tenant_id == tenant_id, model.id == account_id, model.status == "active",
            model.token_version == version,
        )

    def claim_refresh(self, tenant_id: str, account_id: str, version: int, lease_until: datetime, now: datetime) -> bool:
        model = ConnectedAccountModel
        with self.Session.begin() as db:
            result = db.execute(
                update(model).where(
                    *self._where_active(tenant_id, account_id, version),
                    (model.refresh_lease_until.is_(None)) | (model.refresh_lease_until <= now),
                ).values(refresh_lease_until=lease_until)
            )
        return result.rowcount > 0

    def release_refresh(self, tenant_id: str, account_id: str, lease_until: datetime) -> None:
        model = ConnectedAccountModel
        with self.Session.begin() as db:
            db.execute(update(model).where(
                model.tenant_id == tenant_id, model.id == account_id, model.refresh_lease_until == lease_until
            ).values(refresh_lease_until=None))

    def record_refresh(
        self, tenant_id: str, account_id: str, version: int, rotated: str | None, now: datetime, lease_until: datetime
    ) -> int | None:
        values: dict[str, Any] = {"last_used_at": now}
        if rotated is not None:
            sealed = self._seal(tenant_id, account_id, "credential", rotated)
            values.update(
                credential_sealed=sealed.ciphertext, credential_key_id=sealed.key_id, token_version=version + 1,
                updated_at=now,
            )
        model = ConnectedAccountModel
        with self.Session.begin() as db:
            return db.scalar(
                update(model).where(
                    *self._where_active(tenant_id, account_id, version), model.refresh_lease_until == lease_until
                ).values(**values).returning(model.token_version)
            )

    def mark_needs_reauth(
        self, tenant_id: str, account_id: str, version: int, reason: str, lease_until: datetime
    ) -> bool:
        with self.Session.begin() as db:
            result = db.execute(
                update(ConnectedAccountModel).where(
                    *self._where_active(tenant_id, account_id, version),
                    ConnectedAccountModel.refresh_lease_until == lease_until,
                ).values(status="needs_reauth", status_reason=reason, updated_at=func.now())
            )
        return result.rowcount > 0

    def mark_client_broken(self, tenant_id: str, provider: str, reason: str) -> None:
        model = OAuthClientModel
        with self.Session.begin() as db:
            db.execute(update(model).where(model.tenant_id == tenant_id, model.provider == provider)
                       .values(broken_code=reason, updated_at=func.now()))

    def begin_revoke(self, tenant_id: str, account_id: str, now: datetime) -> bool:
        model, links = ConnectedAccountModel, AppConnectionModel
        with self.Session.begin() as db:
            subject = db.scalar(select(model.subject).where(model.tenant_id == tenant_id, model.id == account_id))
            if subject is None:
                return False
            self._lock_person(db, tenant_id, subject)
            row = db.get(model, (tenant_id, account_id), with_for_update=True)
            if row is None or row.status == "revoked":
                return False
            if row.status != "revoking":
                row.status, row.status_reason = "revoking", None
                row.token_version += 1
                row.revoke_requested_at = row.updated_at = now
                row.refresh_lease_until = None
            ended = db.execute(
                delete(links).where(links.tenant_id == tenant_id, links.account_id == account_id)
                .returning(links.subject, links.app_id, links.is_default)
            ).all()
            for subject, app_id, was_default in ended:
                if not was_default:
                    continue
                heir = db.scalar(
                    select(links.account_id).where(
                        links.tenant_id == tenant_id, links.subject == subject, links.app_id == app_id
                    ).order_by(links.connected_at, links.account_id).limit(1)
                )
                if heir is not None:
                    db.execute(update(links).where(
                        links.tenant_id == tenant_id, links.subject == subject, links.app_id == app_id,
                        links.account_id == heir,
                    ).values(is_default=True))
        return True

    def finish_revoke(self, tenant_id: str, account_id: str, now: datetime) -> None:
        model = ConnectedAccountModel
        with self.Session.begin() as db:
            db.execute(
                update(model).where(model.tenant_id == tenant_id, model.id == account_id, model.status == "revoking")
                .values(
                    status="revoked", credential_sealed=None, credential_key_id=None, address_sealed=None,
                    address_key_id=None, granted_scopes=[], revoked_at=now, updated_at=now, not_member_since=None,
                )
            )

    def pending_revocations(self) -> list[tuple[str, str, datetime]]:
        """All tenants (maintenance)."""
        model = ConnectedAccountModel
        with self.Session() as db:
            rows = db.execute(
                select(model.tenant_id, model.id, model.revoke_requested_at)
                .where(model.status == "revoking").order_by(model.revoke_requested_at)
            ).all()
        return [(t, a, at) for t, a, at in rows]

    # -- membership sweep -------------------------------------------------------------------------------------------

    def holders(self) -> list[tuple[str, str, datetime | None]]:
        """All tenants (maintenance): (tenant, person, since when known not to be a member) of everyone holding a
        credential."""
        model = ConnectedAccountModel
        with self.Session() as db:
            rows = db.execute(
                select(model.tenant_id, model.subject, func.min(model.not_member_since))
                .where(model.status.in_(("active", "needs_reauth")))
                .group_by(model.tenant_id, model.subject).order_by(model.tenant_id, model.subject)
            ).all()
        return [(t, s, since) for t, s, since in rows]

    def set_not_member(self, tenant_id: str, subject: str, since: datetime | None) -> None:
        model = ConnectedAccountModel
        with self.Session.begin() as db:
            db.execute(update(model).where(model.tenant_id == tenant_id, model.subject == subject)
                       .values(not_member_since=since))

    # -- connect flows ----------------------------------------------------------------------------------------------

    def create_flow(
        self, tenant_id: str, subject: str, *, app_id: str, provider: str, state_hash: str, verifier: str,
        scopes: Sequence[str], return_to: str, account_id: str | None, another_account: bool, now: datetime,
        ttl: timedelta,
    ) -> str:
        flow_id = str(uuid.uuid4())
        sealed = self._seal(tenant_id, flow_id, "verifier", verifier)
        with self.Session.begin() as db:
            db.add(OAuthFlowModel(
                id=flow_id, tenant_id=tenant_id, subject=subject, app_id=app_id, provider=provider,
                state_hash=state_hash, verifier_sealed=sealed.ciphertext, verifier_key_id=sealed.key_id,
                scopes=list(scopes), return_to=return_to, account_id=account_id, another_account=another_account,
                created_at=now, expires_at=now + ttl,
            ))
        return flow_id

    def _flow(self, row: OAuthFlowModel, **opened: Any) -> FlowRecord:
        return FlowRecord(
            id=row.id, tenant_id=row.tenant_id, subject=row.subject, app_id=row.app_id, provider=row.provider,
            return_to=row.return_to, account_id=row.account_id, another_account=row.another_account,
            scopes=list(row.scopes), expires_at=row.expires_at, **opened,
        )

    def receive_callback(
        self, state_hash: str, now: datetime, *, code: str | None, ticket_hash: str | None
    ) -> FlowRecord | None:
        """Consume a state once: park the code (sealed) and the ticket's hash. `code` None ends the flow (the person
        refused). None for an unknown, used or expired state. The state names the tenant; no caller does."""
        model = OAuthFlowModel
        with self.Session.begin() as db:
            row = db.scalar(
                select(model).where(model.state_hash == state_hash, model.callback_at.is_(None), model.expires_at > now)
                .with_for_update()
            )
            if row is None:
                return None
            row.callback_at = now
            if code is None:
                row.completed_at = now
            else:
                sealed = self._seal(row.tenant_id, row.id, "code", code)
                row.code_sealed, row.code_key_id, row.ticket_hash = sealed.ciphertext, sealed.key_id, ticket_hash
            db.flush()
            return self._flow(row)

    def claim_completion(self, tenant_id: str, subject: str, flow_id: str, now: datetime) -> FlowRecord | None:
        """The starter's one attempt to complete: consumes the flow and opens it. None when it is not this person's,
        has no callback, has expired or was already attempted."""
        model = OAuthFlowModel
        with self.Session.begin() as db:
            row = db.scalar(
                select(model).where(
                    model.id == flow_id, model.tenant_id == tenant_id, model.subject == subject,
                    model.completed_at.is_(None), model.code_sealed.is_not(None), model.expires_at > now,
                ).with_for_update()
            )
            if row is None:
                return None
            row.completed_at = now
            verifier = self._open(tenant_id, row.id, "verifier", row.verifier_sealed, row.verifier_key_id)
            code = self._open(tenant_id, row.id, "code", row.code_sealed, row.code_key_id)
            record = self._flow(row, verifier=verifier, code=code, ticket_hash=row.ticket_hash)
            row.code_sealed = row.code_key_id = None  # used once: nothing to keep
            return record

    def close_flow(self, flow_id: str, ticket_hash: str, now: datetime) -> None:
        """End an attempt whose ticket was presented by somebody who did not start it. The ticket names it, so no
        tenant is asked: that somebody may belong to another one."""
        model = OAuthFlowModel
        with self.Session.begin() as db:
            db.execute(
                update(model).where(model.id == flow_id, model.ticket_hash == ticket_hash, model.completed_at.is_(None))
                .values(completed_at=now, code_sealed=None, code_key_id=None)
            )

    def flow_exists(self, tenant_id: str, subject: str, flow_id: str) -> bool:
        model = OAuthFlowModel
        with self.Session() as db:
            return db.scalar(select(model.id).where(
                model.id == flow_id, model.tenant_id == tenant_id, model.subject == subject
            )) is not None

    def prune_flows(self, before: datetime) -> int:
        """All tenants (maintenance): delete flows that expired before `before`."""
        with self.Session.begin() as db:
            return db.execute(delete(OAuthFlowModel).where(OAuthFlowModel.expires_at < before)).rowcount


# ---------------------------------------------------------------------------------------------------- reseal


@dataclass(frozen=True)
class ResealReport:
    resealed: int  # values moved to the current key
    failed: int  # values no key in the keyring opens (left as they are)


_SEALED = (
    (ConnectedAccountModel, (("address", "address_sealed", "address_key_id"),
                             ("credential", "credential_sealed", "credential_key_id"))),
    (OAuthFlowModel, (("verifier", "verifier_sealed", "verifier_key_id"), ("code", "code_sealed", "code_key_id"))),
)


def reseal(engine: Engine, ring: Keyring, *, tenant_id: str | None = None, batch: int = 200) -> ResealReport:
    """Re-encrypt every sealed value that is not under the current key (a key rotation's step before the old key is
    dropped). Idempotent; each batch is one transaction. `tenant_id` None: every tenant."""
    resealed = failed = 0
    current = ring.current_key_id
    for model, fields in _SEALED:
        for name, sealed_column, key_column in fields:
            sealed_at, key_at = getattr(model, sealed_column), getattr(model, key_column)
            after = ""
            while True:
                with Session(engine) as db, db.begin():
                    query = select(model).where(sealed_at.is_not(None), key_at != current, model.id > after)
                    if tenant_id is not None:
                        query = query.where(model.tenant_id == tenant_id)
                    rows = db.scalars(query.order_by(model.id).limit(batch).with_for_update()).all()
                    for row in rows:
                        context = connected_account_context(row.tenant_id, row.id, name)
                        try:
                            plain = ring.decrypt(bytes(getattr(row, sealed_column)), getattr(row, key_column), context=context)
                        except DecryptionFailed:
                            failed += 1
                            continue
                        sealed = ring.encrypt(plain, context=context)
                        setattr(row, sealed_column, sealed.ciphertext)
                        setattr(row, key_column, sealed.key_id)
                        resealed += 1
                    if rows:
                        after = rows[-1].id
                if len(rows) < batch:
                    break
    return ResealReport(resealed, failed)


__all__ = [
    "ACCOUNT_STATUSES",
    "APP_KINDS",
    "BOT_ACCESS",
    "CLIENT_CHANGED",
    "AccountRecord",
    "AccountRevoking",
    "AppConflict",
    "AppConnectionModel",
    "AppGone",
    "AppRecord",
    "ClientIdChanged",
    "ConnectedAccountModel",
    "ConnectedAccountStore",
    "ConnectionRecord",
    "FlowRecord",
    "IntegrationAppModel",
    "OAuthClientModel",
    "OAuthClientRecord",
    "OAuthFlowModel",
    "ResealReport",
    "reseal",
]
