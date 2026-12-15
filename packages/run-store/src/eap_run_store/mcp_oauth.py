"""MCP OAuth storage (0067_mcp_oauth, an internal design note, section 6): the registered
clients, consent requests, grants, authorization codes and tokens of the platform's authorization server.

Only SHA-256 hex digests of secrets are stored (tokens, codes, the short code, the poll secret, the client secret); the
caller hashes, this module never sees a plaintext secret. A client has no tenant; everything after consent does, and
every read of a grant, code or token row carries its tenant. The two exceptions belong to the platform's own client
screen and span tenants: counting a client's connections, and ending them all when the client is deleted (0068; a
deleted client is kept, marked, for the history of its connections). A grant has exactly one backing tenant API key
(`api_keys.oauth_grant_id`), created in the same transaction as the grant: its `last_used_at` is the grant's.

Time is the caller's `now` (the service's clock), so a test controls it. Single-use rules are one conditional
`UPDATE ... RETURNING`, so two racing callers cannot both win."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterable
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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column, sessionmaker

from eap_run_store.api_keys import ApiKeyModel, ApiKeyStore
from eap_run_store.audit import AuditEntry, add_in_session
from eap_run_store.store import Base

AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
REQUEST_STATUSES = ("pending", "approved", "denied", "expired")
TOKEN_KINDS = ("access", "refresh")
MAX_WRONG_ATTEMPTS_PER_REQUEST = 10
PURGE_BATCH = 1000
PURGE_GRACE = timedelta(days=1)
PENDING_CODE_INDEX = "uq_mcp_oauth_requests_pending_code"


def _ts(name: str, *, default: bool = False, nullable: bool = False) -> Any:
    return mapped_column(
        name, DateTime(timezone=True), nullable=nullable, server_default=text("now()") if default else None
    )


def _list(name: str) -> Any:
    return mapped_column(name, JSONB, nullable=False, server_default=text("'[]'::jsonb"))


class OAuthClientModel(Base):
    __tablename__ = "mcp_oauth_clients"

    id: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    redirect_uris: Mapped[list] = _list("redirect_uris")
    token_endpoint_auth_method: Mapped[str] = mapped_column(String, nullable=False)
    client_secret_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    allowed_scopes: Mapped[list] = _list("allowed_scopes")
    loopback_allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = _ts("created_at", default=True)
    updated_at: Mapped[datetime] = _ts("updated_at", default=True)
    deleted_at: Mapped[datetime | None] = _ts("deleted_at", nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("id", name="mcp_oauth_clients_pkey"),
        CheckConstraint(
            "token_endpoint_auth_method IN ('none', 'client_secret_post', 'client_secret_basic')",
            name="ck_mcp_oauth_clients_auth_method",
        ),
        CheckConstraint(
            "(token_endpoint_auth_method = 'none') = (client_secret_hash IS NULL)", name="ck_mcp_oauth_clients_secret"
        ),
        CheckConstraint(
            "jsonb_typeof(redirect_uris) = 'array' AND jsonb_typeof(allowed_scopes) = 'array'",
            name="ck_mcp_oauth_clients_lists",
        ),
    )


class OAuthRequestModel(Base):
    __tablename__ = "mcp_oauth_requests"

    id: Mapped[str] = mapped_column(String, nullable=False)
    client_id: Mapped[str] = mapped_column(String, nullable=False)
    redirect_uri: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[str | None] = mapped_column(String, nullable=True)
    code_challenge: Mapped[str] = mapped_column(String, nullable=False)
    resource: Mapped[str] = mapped_column(String, nullable=False)
    scopes: Mapped[list] = _list("scopes")
    user_code_hash: Mapped[str] = mapped_column(String, nullable=False)
    poll_secret_hash: Mapped[str] = mapped_column(String, nullable=False)
    browser_binding_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    expires_at: Mapped[datetime] = _ts("expires_at")
    created_at: Mapped[datetime] = _ts("created_at", default=True)
    decided_at: Mapped[datetime | None] = _ts("decided_at", nullable=True)
    tenant_id: Mapped[str | None] = mapped_column(String, nullable=True)
    subject: Mapped[str | None] = mapped_column(String, nullable=True)
    grant_id: Mapped[str | None] = mapped_column(String, nullable=True)
    wrong_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))

    __table_args__ = (
        PrimaryKeyConstraint("id", name="mcp_oauth_requests_pkey"),
        ForeignKeyConstraint(["client_id"], ["mcp_oauth_clients.id"], name="fk_mcp_oauth_requests_client"),
        CheckConstraint(
            "status IN ('pending', 'approved', 'denied', 'expired')", name="ck_mcp_oauth_requests_status"
        ),
        Index(PENDING_CODE_INDEX, "user_code_hash", unique=True, postgresql_where=text("status = 'pending'")),
        Index("ix_mcp_oauth_requests_expires", "expires_at"),
    )


class OAuthGrantModel(Base):
    __tablename__ = "mcp_oauth_grants"

    id: Mapped[str] = mapped_column(String, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    client_id: Mapped[str] = mapped_column(String, nullable=False)
    subject: Mapped[str] = mapped_column(String, nullable=False)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    scopes: Mapped[list] = _list("scopes")
    backing_key_id: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = _ts("created_at", default=True)
    expires_at: Mapped[datetime] = _ts("expires_at")
    revoked_at: Mapped[datetime | None] = _ts("revoked_at", nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(String, nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    consent: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))

    __table_args__ = (
        PrimaryKeyConstraint("id", name="mcp_oauth_grants_pkey"),
        UniqueConstraint("tenant_id", "id", name="uq_mcp_oauth_grants_tenant_id_id"),
        ForeignKeyConstraint(["client_id"], ["mcp_oauth_clients.id"], name="fk_mcp_oauth_grants_client"),
        Index("ix_mcp_oauth_grants_tenant_subject", "tenant_id", "subject"),
        Index("ix_mcp_oauth_grants_backing_key", "tenant_id", "backing_key_id"),
    )


class OAuthCodeModel(Base):
    __tablename__ = "mcp_oauth_codes"

    code_hash: Mapped[str] = mapped_column(String, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    grant_id: Mapped[str] = mapped_column(String, nullable=False)
    client_id: Mapped[str] = mapped_column(String, nullable=False)
    redirect_uri: Mapped[str] = mapped_column(String, nullable=False)
    code_challenge: Mapped[str] = mapped_column(String, nullable=False)
    resource: Mapped[str] = mapped_column(String, nullable=False)
    expires_at: Mapped[datetime] = _ts("expires_at")
    consumed_at: Mapped[datetime | None] = _ts("consumed_at", nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("code_hash", name="mcp_oauth_codes_pkey"),
        ForeignKeyConstraint(
            ["tenant_id", "grant_id"], ["mcp_oauth_grants.tenant_id", "mcp_oauth_grants.id"],
            name="fk_mcp_oauth_codes_grant", ondelete="CASCADE",
        ),
        Index("ix_mcp_oauth_codes_expires", "expires_at"),
    )


class OAuthTokenModel(Base):
    __tablename__ = "mcp_oauth_tokens"

    token_hash: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    grant_id: Mapped[str] = mapped_column(String, nullable=False)
    resource: Mapped[str] = mapped_column(String, nullable=False)
    expires_at: Mapped[datetime] = _ts("expires_at")
    rotated_at: Mapped[datetime | None] = _ts("rotated_at", nullable=True)
    revoked_at: Mapped[datetime | None] = _ts("revoked_at", nullable=True)
    created_at: Mapped[datetime] = _ts("created_at", default=True)

    __table_args__ = (
        PrimaryKeyConstraint("token_hash", name="mcp_oauth_tokens_pkey"),
        ForeignKeyConstraint(
            ["tenant_id", "grant_id"], ["mcp_oauth_grants.tenant_id", "mcp_oauth_grants.id"],
            name="fk_mcp_oauth_tokens_grant", ondelete="CASCADE",
        ),
        CheckConstraint("kind IN ('access', 'refresh')", name="ck_mcp_oauth_tokens_kind"),
        Index("ix_mcp_oauth_tokens_grant", "grant_id", "kind", "created_at"),
        Index("ix_mcp_oauth_tokens_expires", "expires_at"),
    )


# ------------------------------------------------------------------------------------------------------ records


@dataclass(frozen=True)
class ClientRecord:
    id: str
    name: str
    redirect_uris: tuple[str, ...]
    token_endpoint_auth_method: str
    allowed_scopes: frozenset[str]
    loopback_allowed: bool
    enabled: bool
    created_at: datetime
    updated_at: datetime
    # Never shown: the hash of the client secret of a confidential client.
    client_secret_hash: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class RequestRecord:
    id: str
    client_id: str
    redirect_uri: str
    state: str | None = field(repr=False)
    code_challenge: str = field(repr=False)
    resource: str
    scopes: frozenset[str]
    status: str
    expires_at: datetime
    created_at: datetime
    decided_at: datetime | None
    tenant_id: str | None
    subject: str | None
    grant_id: str | None
    wrong_attempts: int
    user_code_hash: str = field(repr=False)
    poll_secret_hash: str = field(repr=False)
    browser_binding_hash: str | None = field(repr=False)


@dataclass(frozen=True)
class GrantRecord:
    id: str
    tenant_id: str
    client_id: str
    subject: str
    display_name: str
    scopes: frozenset[str]
    backing_key_id: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    revoked_by: str | None
    revoke_reason: str | None
    consent: dict[str, Any]
    # The backing key's `last_used_at`: a grant has one owner of "last used" (the key).
    last_used_at: datetime | None = None

    def active(self, now: datetime) -> bool:
        return self.revoked_at is None and self.expires_at > now


@dataclass(frozen=True)
class CodeRecord:
    code_hash: str = field(repr=False)
    tenant_id: str
    grant_id: str
    client_id: str
    redirect_uri: str
    code_challenge: str = field(repr=False)
    resource: str
    expires_at: datetime
    consumed_at: datetime | None
    # True when the code had already been redeemed: the service revokes the grant it produced.
    replay: bool = False


@dataclass(frozen=True)
class TokenRecord:
    token_hash: str = field(repr=False)
    kind: str
    tenant_id: str
    grant_id: str
    resource: str
    expires_at: datetime
    rotated_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class RefreshReplay:
    """A refresh token that was already rotated, presented again."""

    grant_id: str
    tenant_id: str
    rotated_at: datetime


class UserCodeCollision(Exception):
    """Another pending request holds this short code: the caller draws a new one."""


class RequestNotClaimable(Exception):
    """The request cannot be approved: `request_not_found` (unknown, expired) or `request_already_decided`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class TooManyGrants(Exception):
    def __init__(self, limit: int) -> None:
        super().__init__(limit)
        self.limit = limit


def _client(row: OAuthClientModel) -> ClientRecord:
    return ClientRecord(
        id=row.id, name=row.name, redirect_uris=tuple(row.redirect_uris),
        token_endpoint_auth_method=row.token_endpoint_auth_method, allowed_scopes=frozenset(row.allowed_scopes),
        loopback_allowed=row.loopback_allowed, enabled=row.enabled, created_at=row.created_at,
        updated_at=row.updated_at, client_secret_hash=row.client_secret_hash,
    )


def _request(row: OAuthRequestModel) -> RequestRecord:
    return RequestRecord(
        id=row.id, client_id=row.client_id, redirect_uri=row.redirect_uri, state=row.state,
        code_challenge=row.code_challenge, resource=row.resource, scopes=frozenset(row.scopes), status=row.status,
        expires_at=row.expires_at, created_at=row.created_at, decided_at=row.decided_at, tenant_id=row.tenant_id,
        subject=row.subject, grant_id=row.grant_id, wrong_attempts=row.wrong_attempts,
        user_code_hash=row.user_code_hash, poll_secret_hash=row.poll_secret_hash,
        browser_binding_hash=row.browser_binding_hash,
    )


def _grant(row: OAuthGrantModel, last_used_at: datetime | None = None) -> GrantRecord:
    return GrantRecord(
        id=row.id, tenant_id=row.tenant_id, client_id=row.client_id, subject=row.subject,
        display_name=row.display_name, scopes=frozenset(row.scopes), backing_key_id=row.backing_key_id,
        created_at=row.created_at, expires_at=row.expires_at, revoked_at=row.revoked_at, revoked_by=row.revoked_by,
        revoke_reason=row.revoke_reason, consent=dict(row.consent or {}), last_used_at=last_used_at,
    )


def _code(row: OAuthCodeModel, replay: bool = False) -> CodeRecord:
    return CodeRecord(
        code_hash=row.code_hash, tenant_id=row.tenant_id, grant_id=row.grant_id, client_id=row.client_id,
        redirect_uri=row.redirect_uri, code_challenge=row.code_challenge, resource=row.resource,
        expires_at=row.expires_at, consumed_at=row.consumed_at, replay=replay,
    )


def _token(row: OAuthTokenModel) -> TokenRecord:
    return TokenRecord(
        token_hash=row.token_hash, kind=row.kind, tenant_id=row.tenant_id, grant_id=row.grant_id,
        resource=row.resource, expires_at=row.expires_at, rotated_at=row.rotated_at, revoked_at=row.revoked_at,
        created_at=row.created_at,
    )


def _grant_with_use(session: Session, row: OAuthGrantModel) -> GrantRecord:
    used = session.execute(
        select(ApiKeyModel.last_used_at).where(ApiKeyModel.tenant_id == row.tenant_id, ApiKeyModel.id == row.backing_key_id)
    ).scalar_one_or_none()
    return _grant(row, used)


def _new_code(request: OAuthRequestModel, code_hash: str, expires_at: datetime) -> OAuthCodeModel:
    """The code row of an approved request (its tenant and grant are set)."""
    return OAuthCodeModel(
        code_hash=code_hash, tenant_id=request.tenant_id, grant_id=request.grant_id, client_id=request.client_id,
        redirect_uri=request.redirect_uri, code_challenge=request.code_challenge, resource=request.resource,
        expires_at=expires_at,
    )


def _revoke_grant_rows(
    session: Session, tenant_id: str, grant: OAuthGrantModel, revoked_by: str, reason: str | None, now: datetime
) -> None:
    """Grant, backing key and every token of the grant, in the caller's transaction (idempotent: first time stays)."""
    if grant.revoked_at is None:
        grant.revoked_at = now
        grant.revoked_by = revoked_by
        grant.revoke_reason = reason
    session.execute(
        update(ApiKeyModel)
        .where(ApiKeyModel.tenant_id == tenant_id, ApiKeyModel.id == grant.backing_key_id, ApiKeyModel.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    session.execute(
        update(OAuthTokenModel)
        .where(OAuthTokenModel.tenant_id == tenant_id, OAuthTokenModel.grant_id == grant.id, OAuthTokenModel.revoked_at.is_(None))
        .values(revoked_at=now)
    )


def _client_lists(name: str, redirect_uris: Iterable[str]) -> tuple[str, list[str]]:
    """The name and redirect URIs as a client keeps them: trimmed, without repeats, neither of them empty."""
    uris = list(dict.fromkeys(redirect_uris))
    if not name.strip() or not uris:
        raise ValueError("a client needs a name and at least one redirect URI")
    return name.strip(), uris


class McpOAuthStore:
    """The authorization server's rows. Every method opens its own transaction."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.Session = sessionmaker(bind=engine)

    # -- clients (platform level, no tenant) --------------------------------------------------------------------

    def create_client(
        self, *, name: str, redirect_uris: Iterable[str], auth_method: str, client_secret_hash: str | None,
        allowed_scopes: Iterable[str], loopback_allowed: bool = False,
    ) -> ClientRecord:
        if auth_method not in AUTH_METHODS:
            raise ValueError(f"unknown token endpoint auth method; known: {', '.join(AUTH_METHODS)}")
        name, uris = _client_lists(name, redirect_uris)
        with self.Session() as session, session.begin():
            row = OAuthClientModel(
                id=f"oc_{secrets.token_hex(10)}", name=name, redirect_uris=uris,
                token_endpoint_auth_method=auth_method, client_secret_hash=client_secret_hash,
                allowed_scopes=sorted(set(allowed_scopes)), loopback_allowed=loopback_allowed,
            )
            session.add(row)
            session.flush()
            session.refresh(row)
            return _client(row)

    def get_client(self, client_id: str) -> ClientRecord | None:
        """The client; None for an unknown or deleted one."""
        with self.Session() as session:
            row = session.get(OAuthClientModel, client_id)
            return None if row is None or row.deleted_at is not None else _client(row)

    def list_clients(self, *, include_deleted: bool = False) -> list[ClientRecord]:
        """The registered clients, oldest first. `include_deleted` is for naming the client of an old connection."""
        query = select(OAuthClientModel).order_by(OAuthClientModel.created_at, OAuthClientModel.id)
        if not include_deleted:
            query = query.where(OAuthClientModel.deleted_at.is_(None))
        with self.Session() as session:
            return [_client(row) for row in session.execute(query).scalars()]

    @staticmethod
    def _locked_client(session: Session, client_id: str) -> OAuthClientModel | None:
        """The row of a client that is not deleted, locked against another change. `FOR NO KEY UPDATE`: an approval
        inserting a grant of this client (its foreign key) is not blocked, so the two cannot deadlock."""
        return session.execute(
            select(OAuthClientModel)
            .where(OAuthClientModel.id == client_id, OAuthClientModel.deleted_at.is_(None))
            .with_for_update(key_share=True)
        ).scalar_one_or_none()

    def update_client(
        self, client_id: str, *, name: str | None = None, redirect_uris: Iterable[str] | None = None,
        allowed_scopes: Iterable[str] | None = None, enabled: bool | None = None,
        audit: Callable[[ClientRecord, ClientRecord], Iterable[AuditEntry]] | None = None,
    ) -> ClientRecord | None:
        """Change the given fields (None keeps one), and add the entries `audit(before, after)` returns, in one
        transaction. The id, the authentication method, the secret and the loopback flag never change. None for an
        unknown client."""
        with self.Session() as session, session.begin():
            row = self._locked_client(session, client_id)
            if row is None:
                return None
            before = _client(row)
            new_name, uris = _client_lists(
                before.name if name is None else name,
                before.redirect_uris if redirect_uris is None else redirect_uris,
            )
            scopes = sorted(before.allowed_scopes if allowed_scopes is None else set(allowed_scopes))
            if not scopes:
                raise ValueError("a client needs at least one scope")
            row.name, row.redirect_uris, row.allowed_scopes = new_name, uris, scopes
            row.enabled = before.enabled if enabled is None else enabled
            row.updated_at = func.now()
            session.flush()
            session.refresh(row)
            after = _client(row)
            for entry in (audit(before, after) if audit is not None else ()):
                add_in_session(session, entry)
            return after

    def delete_client(
        self, client_id: str, *, revoked_by: str, reason: str, now: datetime,
        audit: Callable[[ClientRecord, list[GrantRecord]], Iterable[AuditEntry]] | None = None,
    ) -> list[GrantRecord] | None:
        """In one transaction: mark the client deleted (and disabled), expire its pending requests, revoke every active
        grant of it in every tenant with its backing key and tokens, and add what `audit(client, ended)` returns. The
        ended grants; None for an unknown or already deleted client."""
        with self.Session() as session, session.begin():
            row = self._locked_client(session, client_id)
            if row is None:
                return None
            row.enabled, row.deleted_at, row.updated_at = False, now, func.now()
            # Requests first: an approval under way holds its request, so this waits for it and the grants read below
            # include the one it made; one that comes later finds its request expired.
            session.execute(
                update(OAuthRequestModel)
                .where(OAuthRequestModel.client_id == client_id, OAuthRequestModel.status == "pending")
                .values(status="expired", decided_at=now)
            )
            grants = session.execute(
                select(OAuthGrantModel)
                .where(OAuthGrantModel.client_id == client_id, OAuthGrantModel.revoked_at.is_(None),
                       OAuthGrantModel.expires_at > now)
                .order_by(OAuthGrantModel.tenant_id, OAuthGrantModel.id)
                .with_for_update()
            ).scalars().all()
            for grant in grants:
                _revoke_grant_rows(session, grant.tenant_id, grant, revoked_by, reason, now)
            session.flush()
            session.refresh(row)
            ended = [_grant_with_use(session, grant) for grant in grants]
            for entry in (audit(_client(row), ended) if audit is not None else ()):
                add_in_session(session, entry)
            return ended

    def count_active_grants_by_client(self, now: datetime) -> dict[str, int]:
        """How many live connections each client holds, over every tenant (counts only); none is left out."""
        with self.Session() as session:
            rows = session.execute(
                select(OAuthGrantModel.client_id, func.count())
                .where(OAuthGrantModel.revoked_at.is_(None), OAuthGrantModel.expires_at > now)
                .group_by(OAuthGrantModel.client_id)
            ).all()
            return {client_id: count for client_id, count in rows}

    # -- authorization requests -----------------------------------------------------------------------------------

    def create_request(
        self, *, client_id: str, redirect_uri: str, state: str | None, code_challenge: str, resource: str,
        scopes: Iterable[str], user_code_hash: str, poll_secret_hash: str, browser_binding_hash: str | None,
        expires_at: datetime, now: datetime,
    ) -> str:
        """A pending request; its id. UserCodeCollision when another live pending request holds the short code."""
        request_id = secrets.token_urlsafe(18)
        with self.Session() as session:
            try:
                with session.begin():
                    # A pending row that ran out of time no longer holds its code.
                    session.execute(
                        update(OAuthRequestModel)
                        .where(
                            OAuthRequestModel.user_code_hash == user_code_hash, OAuthRequestModel.status == "pending",
                            OAuthRequestModel.expires_at <= now,
                        )
                        .values(status="expired")
                    )
                    session.add(OAuthRequestModel(
                        id=request_id, client_id=client_id, redirect_uri=redirect_uri, state=state,
                        code_challenge=code_challenge, resource=resource, scopes=sorted(set(scopes)),
                        user_code_hash=user_code_hash, poll_secret_hash=poll_secret_hash,
                        browser_binding_hash=browser_binding_hash, status="pending", expires_at=expires_at,
                    ))
            except IntegrityError as error:
                if PENDING_CODE_INDEX in str(error.orig):
                    raise UserCodeCollision() from None
                raise
        return request_id

    def get_request(self, request_id: str) -> RequestRecord | None:
        with self.Session() as session:
            row = session.get(OAuthRequestModel, request_id)
            return None if row is None else _request(row)

    def find_pending_by_code_hash(self, user_code_hash: str, now: datetime) -> RequestRecord | None:
        with self.Session() as session:
            row = session.execute(
                select(OAuthRequestModel).where(
                    OAuthRequestModel.user_code_hash == user_code_hash, OAuthRequestModel.status == "pending",
                    OAuthRequestModel.expires_at > now,
                )
            ).scalar_one_or_none()
            return None if row is None else _request(row)

    def count_wrong_attempt(self, request_id: str, now: datetime) -> int:
        """Count one wrong code typed against this request; the tenth expires it. The new count (0 for an unknown id)."""
        with self.Session() as session, session.begin():
            row = session.execute(
                update(OAuthRequestModel)
                .where(OAuthRequestModel.id == request_id, OAuthRequestModel.status == "pending")
                .values(wrong_attempts=OAuthRequestModel.wrong_attempts + 1)
                .returning(OAuthRequestModel)
            ).scalar_one_or_none()
            if row is None:
                return 0
            if row.wrong_attempts >= MAX_WRONG_ATTEMPTS_PER_REQUEST:
                row.status = "expired"
                row.decided_at = now
            return row.wrong_attempts

    def deny_request(self, request_id: str, now: datetime) -> bool:
        with self.Session() as session, session.begin():
            done = session.execute(
                update(OAuthRequestModel)
                .where(OAuthRequestModel.id == request_id, OAuthRequestModel.status == "pending",
                       OAuthRequestModel.expires_at > now)
                .values(status="denied", decided_at=now)
                .returning(OAuthRequestModel.id)
            ).scalar_one_or_none()
            return done is not None

    def expire_request(self, request_id: str, now: datetime) -> None:
        """Mark a pending request whose time ran out as expired (idempotent)."""
        with self.Session() as session, session.begin():
            session.execute(
                update(OAuthRequestModel)
                .where(OAuthRequestModel.id == request_id, OAuthRequestModel.status == "pending",
                       OAuthRequestModel.expires_at <= now)
                .values(status="expired", decided_at=now)
            )

    # -- grants and their backing keys ---------------------------------------------------------------------------

    def _create_grant(
        self, session: Session, *, tenant_id: str, client_id: str, subject: str, display_name: str,
        scopes: Iterable[str], expires_at: datetime, consent: dict[str, Any], key_store: ApiKeyStore, key_name: str,
        audit: Callable[[GrantRecord], AuditEntry] | None,
    ) -> GrantRecord:
        grant_id = f"og_{secrets.token_hex(12)}"
        created = key_store.create(
            tenant_id, name=key_name, created_by=subject, scopes=list(scopes), expires_at=expires_at,
            oauth_grant_id=grant_id, session=session,
        )
        row = OAuthGrantModel(
            id=grant_id, tenant_id=tenant_id, client_id=client_id, subject=subject, display_name=display_name,
            scopes=sorted(set(scopes)), backing_key_id=created.record.id, expires_at=expires_at, consent=consent,
        )
        session.add(row)
        session.flush()
        session.refresh(row)
        record = _grant(row, None)
        if audit is not None:
            add_in_session(session, audit(record))
        return record

    def create_grant_with_key(
        self, *, tenant_id: str, client_id: str, subject: str, display_name: str, scopes: Iterable[str],
        expires_at: datetime, consent: dict[str, Any], key_store: ApiKeyStore, key_name: str,
        audit: Callable[[GrantRecord], AuditEntry] | None = None,
    ) -> GrantRecord:
        """A grant and its backing key in one transaction. The key's secret is discarded: nothing can present it."""
        with self.Session() as session, session.begin():
            return self._create_grant(
                session, tenant_id=tenant_id, client_id=client_id, subject=subject, display_name=display_name,
                scopes=scopes, expires_at=expires_at, consent=consent, key_store=key_store, key_name=key_name,
                audit=audit,
            )

    def approve_with_grant(
        self, *, request_id: str, tenant_id: str, subject: str, display_name: str, scopes: Iterable[str],
        grant_expires_at: datetime, consent: dict[str, Any], key_store: ApiKeyStore, key_name: str,
        now: datetime, max_grants: int, audit: Callable[[GrantRecord], AuditEntry] | None = None,
        code_hash: str | None = None, code_expires_at: datetime | None = None,
    ) -> GrantRecord:
        """One transaction: claim the pending request first (`UPDATE ... WHERE status = 'pending' AND expires_at > now`),
        and only if it was won create the grant, the backing key and the audit row. The loser of a race, an expired
        request or a decided one creates nothing (RequestNotClaimable). TooManyGrants when the tenant already holds
        `max_grants` active grants. The authorization code's plaintext must reach the client's redirect URI, so it is
        usually made when the authorize page polls (`issue_code_for_request`). An approver that delivers it itself
        passes `code_hash` and `code_expires_at`: the code then exists as soon as the request reads as approved, so no
        poll can slip in between."""
        with self.Session() as session, session.begin():
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"mcp_oauth_grants:{tenant_id}"}
            )
            claimed = session.execute(
                update(OAuthRequestModel)
                .where(OAuthRequestModel.id == request_id, OAuthRequestModel.status == "pending",
                       OAuthRequestModel.expires_at > now)
                .values(status="approved", decided_at=now, tenant_id=tenant_id, subject=subject)
                .returning(OAuthRequestModel)
            ).scalar_one_or_none()
            if claimed is None:
                found = session.get(OAuthRequestModel, request_id)
                if found is not None and found.status in ("approved", "denied"):
                    raise RequestNotClaimable("request_already_decided")
                raise RequestNotClaimable("request_not_found")
            active = session.execute(
                select(func.count()).select_from(OAuthGrantModel)
                .where(OAuthGrantModel.tenant_id == tenant_id, OAuthGrantModel.revoked_at.is_(None),
                       OAuthGrantModel.expires_at > now)
            ).scalar_one()
            if active >= max_grants:
                raise TooManyGrants(max_grants)  # rolls the claim back: the request stays pending
            grant = self._create_grant(
                session, tenant_id=tenant_id, client_id=claimed.client_id, subject=subject, display_name=display_name,
                scopes=scopes, expires_at=grant_expires_at, consent=consent, key_store=key_store, key_name=key_name,
                audit=audit,
            )
            claimed.grant_id = grant.id
            if code_hash is not None and code_expires_at is not None:
                session.add(_new_code(claimed, code_hash, code_expires_at))
            return grant

    def issue_code_for_request(
        self, request_id: str, code_hash: str, expires_at: datetime, *, keep_live_at: datetime | None = None
    ) -> bool | None:
        """The authorization code of an approved request, for the popup that holds the poll secret. At most one code of
        the grant is live: an earlier unredeemed one (a response the popup never received) is replaced. False when the
        request is not approved, or the grant's code was already redeemed (nothing more to deliver). With
        `keep_live_at`, an unredeemed code still live at that time is not replaced: None."""
        with self.Session() as session, session.begin():
            row = session.execute(
                select(OAuthRequestModel).where(OAuthRequestModel.id == request_id).with_for_update()
            ).scalar_one_or_none()
            if row is None or row.status != "approved" or row.grant_id is None or row.tenant_id is None:
                return False
            codes = session.execute(
                select(OAuthCodeModel).where(OAuthCodeModel.tenant_id == row.tenant_id, OAuthCodeModel.grant_id == row.grant_id)
            ).scalars().all()
            if any(code.consumed_at is not None for code in codes):
                return False
            if keep_live_at is not None and any(code.expires_at > keep_live_at for code in codes):
                return None
            for code in codes:
                session.delete(code)
            session.flush()
            session.add(_new_code(row, code_hash, expires_at))
            return True

    def get_grant(self, tenant_id: str, grant_id: str) -> GrantRecord | None:
        with self.Session() as session:
            row = session.execute(
                select(OAuthGrantModel).where(OAuthGrantModel.tenant_id == tenant_id, OAuthGrantModel.id == grant_id)
            ).scalar_one_or_none()
            return None if row is None else _grant_with_use(session, row)

    def grant_of_key(self, tenant_id: str, key_id: str) -> GrantRecord | None:
        """The connection a backing key belongs to; None for a key that backs none."""
        with self.Session() as session:
            row = session.execute(
                select(OAuthGrantModel).where(
                    OAuthGrantModel.tenant_id == tenant_id, OAuthGrantModel.backing_key_id == key_id
                )
            ).scalar_one_or_none()
            return None if row is None else _grant_with_use(session, row)

    def list_grants(
        self, tenant_id: str, *, subject: str | None = None, key_id: str | None = None
    ) -> list[GrantRecord]:
        """The tenant's grants, newest first, optionally one person's or one backing key's."""
        query = select(OAuthGrantModel, ApiKeyModel.last_used_at).outerjoin(
            ApiKeyModel,
            (ApiKeyModel.tenant_id == OAuthGrantModel.tenant_id) & (ApiKeyModel.id == OAuthGrantModel.backing_key_id),
        ).where(OAuthGrantModel.tenant_id == tenant_id)
        if subject is not None:
            query = query.where(OAuthGrantModel.subject == subject)
        if key_id is not None:
            query = query.where(OAuthGrantModel.backing_key_id == key_id)
        with self.Session() as session:
            rows = session.execute(query.order_by(OAuthGrantModel.created_at.desc(), OAuthGrantModel.id.desc())).all()
            return [_grant(grant, used) for grant, used in rows]

    def count_active_grants(self, tenant_id: str, now: datetime) -> int:
        with self.Session() as session:
            return session.execute(
                select(func.count()).select_from(OAuthGrantModel)
                .where(OAuthGrantModel.tenant_id == tenant_id, OAuthGrantModel.revoked_at.is_(None),
                       OAuthGrantModel.expires_at > now)
            ).scalar_one()

    def revoke_grant(
        self, tenant_id: str, grant_id: str, revoked_by: str, reason: str | None, now: datetime,
        audit: Callable[[GrantRecord], AuditEntry] | None = None,
    ) -> GrantRecord | None:
        """Revoke the grant, its backing key and every token of it at once (idempotent); None for an unknown grant."""
        with self.Session() as session, session.begin():
            row = session.execute(
                select(OAuthGrantModel).where(OAuthGrantModel.tenant_id == tenant_id, OAuthGrantModel.id == grant_id)
                .with_for_update()
            ).scalar_one_or_none()
            if row is None:
                return None
            _revoke_grant_rows(session, tenant_id, row, revoked_by, reason, now)
            session.flush()
            record = _grant_with_use(session, row)
            if audit is not None:
                add_in_session(session, audit(record))
            return record

    def revoke_grants_of_key(self, tenant_id: str, key_id: str, revoked_by: str, now: datetime) -> int:
        """Revoke every grant whose backing key is `key_id` (a key revoked on its own page). How many it cut."""
        with self.Session() as session, session.begin():
            rows = session.execute(
                select(OAuthGrantModel).where(
                    OAuthGrantModel.tenant_id == tenant_id, OAuthGrantModel.backing_key_id == key_id,
                    OAuthGrantModel.revoked_at.is_(None),
                ).with_for_update()
            ).scalars().all()
            for row in rows:
                _revoke_grant_rows(session, tenant_id, row, revoked_by, "key_revoked", now)
            return len(rows)

    # -- codes and tokens ----------------------------------------------------------------------------------------

    def issue_code(
        self, *, code_hash: str, tenant_id: str, grant_id: str, client_id: str, redirect_uri: str,
        code_challenge: str, resource: str, expires_at: datetime,
    ) -> None:
        with self.Session() as session, session.begin():
            session.add(OAuthCodeModel(
                code_hash=code_hash, tenant_id=tenant_id, grant_id=grant_id, client_id=client_id,
                redirect_uri=redirect_uri, code_challenge=code_challenge, resource=resource, expires_at=expires_at,
            ))

    def redeem_code(self, code_hash: str, now: datetime) -> CodeRecord | None:
        """Single use: the live code, consumed now. A code already consumed comes back with `replay=True`; an unknown or
        expired one is None."""
        with self.Session() as session, session.begin():
            row = session.execute(
                update(OAuthCodeModel)
                .where(OAuthCodeModel.code_hash == code_hash, OAuthCodeModel.consumed_at.is_(None),
                       OAuthCodeModel.expires_at > now)
                .values(consumed_at=now).returning(OAuthCodeModel)
            ).scalar_one_or_none()
            if row is not None:
                return _code(row)
            seen = session.get(OAuthCodeModel, code_hash)
            return None if seen is None or seen.consumed_at is None else _code(seen, replay=True)

    def issue_tokens(
        self, *, tenant_id: str, grant_id: str, resource: str, access_hash: str, access_expires_at: datetime,
        refresh_hash: str, refresh_expires_at: datetime,
    ) -> None:
        with self.Session() as session, session.begin():
            self._add_tokens(
                session, tenant_id, grant_id, resource, access_hash, access_expires_at, refresh_hash, refresh_expires_at
            )

    @staticmethod
    def _add_tokens(
        session: Session, tenant_id: str, grant_id: str, resource: str, access_hash: str, access_expires_at: datetime,
        refresh_hash: str, refresh_expires_at: datetime,
    ) -> None:
        for kind, digest, expires in (
            ("access", access_hash, access_expires_at), ("refresh", refresh_hash, refresh_expires_at)
        ):
            session.add(OAuthTokenModel(
                token_hash=digest, kind=kind, tenant_id=tenant_id, grant_id=grant_id, resource=resource,
                expires_at=expires,
            ))

    def lookup_access(self, token_hash: str, now: datetime) -> TokenRecord | None:
        """The live access token with this hash: not expired, not revoked."""
        with self.Session() as session:
            row = session.execute(
                select(OAuthTokenModel).where(
                    OAuthTokenModel.token_hash == token_hash, OAuthTokenModel.kind == "access",
                    OAuthTokenModel.revoked_at.is_(None), OAuthTokenModel.expires_at > now,
                )
            ).scalar_one_or_none()
            return None if row is None else _token(row)

    def lookup_refresh(self, token_hash: str) -> TokenRecord | None:
        """The refresh token row with this hash, in any state (the service reads its grant)."""
        with self.Session() as session:
            row = session.execute(
                select(OAuthTokenModel).where(OAuthTokenModel.token_hash == token_hash, OAuthTokenModel.kind == "refresh")
            ).scalar_one_or_none()
            return None if row is None else _token(row)

    def rotate_refresh(
        self, *, old_hash: str, new_access_hash: str, new_refresh_hash: str, now: datetime,
        access_expires_at: datetime, refresh_expires_at: datetime,
    ) -> TokenRecord | RefreshReplay | None:
        """Use a refresh token once: mark it rotated and issue the next pair for the same grant and resource. Returns
        the rotated token's record. A token already rotated is a RefreshReplay (the service decides, by `rotated_at`,
        whether it is a retry or theft); unknown, expired or revoked is None."""
        with self.Session() as session, session.begin():
            row = session.execute(
                update(OAuthTokenModel)
                .where(OAuthTokenModel.token_hash == old_hash, OAuthTokenModel.kind == "refresh",
                       OAuthTokenModel.rotated_at.is_(None), OAuthTokenModel.revoked_at.is_(None),
                       OAuthTokenModel.expires_at > now)
                .values(rotated_at=now).returning(OAuthTokenModel)
            ).scalar_one_or_none()
            if row is None:
                seen = session.execute(
                    select(OAuthTokenModel).where(OAuthTokenModel.token_hash == old_hash, OAuthTokenModel.kind == "refresh")
                ).scalar_one_or_none()
                if seen is not None and seen.rotated_at is not None and seen.revoked_at is None:
                    return RefreshReplay(grant_id=seen.grant_id, tenant_id=seen.tenant_id, rotated_at=seen.rotated_at)
                return None
            record = _token(row)
            self._add_tokens(
                session, row.tenant_id, row.grant_id, row.resource, new_access_hash, access_expires_at,
                new_refresh_hash, refresh_expires_at,
            )
            return record

    def revoke_token(self, token_hash: str, now: datetime) -> TokenRecord | None:
        """Revoke one token (idempotent); its record, or None when no such token exists."""
        with self.Session() as session, session.begin():
            row = session.execute(
                select(OAuthTokenModel).where(OAuthTokenModel.token_hash == token_hash).with_for_update()
            ).scalar_one_or_none()
            if row is None:
                return None
            if row.revoked_at is None:
                row.revoked_at = now
            return _token(row)

    def purge_expired(self, now: datetime) -> int:
        """Delete requests, codes and tokens that expired more than a day ago, at most PURGE_BATCH of each kind."""
        cutoff = now - PURGE_GRACE
        total = 0
        with self.Session() as session, session.begin():
            for model in (OAuthRequestModel, OAuthCodeModel, OAuthTokenModel):
                key = model.__table__.primary_key.columns.values()[0]
                doomed = select(key).where(model.expires_at < cutoff).limit(PURGE_BATCH)
                total += session.execute(delete(model).where(key.in_(doomed))).rowcount or 0
        return total
