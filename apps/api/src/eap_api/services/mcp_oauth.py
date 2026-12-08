"""The MCP OAuth authorization server's business rules (docs/mcp-control.md, "Connect an OAuth client").

A chat product (a registered client) connects to the MCP control endpoint without a pasted key. The person approves it
in Studio by typing a short code, and the connection becomes a grant with a backing tenant API key.

A request, from its start to its end (the store holds the state; every move is one conditional UPDATE):

    begin_authorize ──> pending ──approve (editor+, code typed)──> approved ──poll (first)──> code issued
                           │                                          │
                           ├─deny──> denied                           └─token endpoint: code (once) ──> access + refresh
                           └─ttl / 10 wrong tries ──> expired                                            │
                                                                       refresh rotates; a replay after 60 s, or a replayed
                                                                       code, revokes the grant and its backing key

Who takes the code to the client: the authorize page, by polling. When the approval is made in the browser that opened
that page (its cookie), the code is made with the approval instead and the approve answer carries the redirect; the page
then delivers nothing unless that code runs out unused.

Nothing here imports `fastapi` or `starlette`. Errors are `OAuthProtocolError` (an RFC 6749 body, the token endpoint) and
`ConsentRefused` (a person-facing refusal with a stable code). No credential, code or state ever reaches an audit row."""

from __future__ import annotations

import asyncio
import hmac
import logging
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar
from urllib.parse import urlencode, urlsplit

from eap_iam import PolicyUnavailable, Principal, ResourceRef
from eap_oauth_server import pkce, tokens, user_code
from eap_oauth_server.authorize import AuthorizeParams, cap_scopes, client_cap, validate
from eap_oauth_server.errors import OAuthError
from eap_run_store import (
    ApiKeyStore,
    ClientRecord,
    GrantRecord,
    McpOAuthStore,
    RefreshReplay,
    RequestNotClaimable,
    RequestRecord,
    TooManyGrants,
    UserCodeCollision,
)
from eap_run_store.audit import AuditEntry, AuditStore

from eap_api.mcp_oauth_settings import McpOAuthSettings
from eap_api.services.authz import AuthzService
from eap_api.services.errors import Forbidden, InvalidInput, NotFound, ServiceError, Unavailable

log = logging.getLogger(__name__)
T = TypeVar("T")

CODE_SECONDS = 60  # an authorization code is redeemed within a minute of the popup receiving it
REFRESH_REPLAY_GRACE_SECONDS = 60  # a replay this soon after rotation is a retry, not theft
WRONG_CODE_LIMIT = 10
WRONG_CODE_WINDOW_SECONDS = 15 * 60
KNOWN_CLIENT_SCOPES = frozenset({"mcp", "architect", "manage"})
SECRET_METHODS = ("client_secret_post", "client_secret_basic")
KEY_NAME_LIMIT = 120


class OAuthProtocolError(ServiceError):
    """An RFC 6749 error for the token endpoint: `code` is one of the fixed catalogue; no request value reaches the text."""

    def __init__(self, code: str) -> None:
        self.oauth = OAuthError(code)  # refuses a code outside the catalogue
        super().__init__(self.oauth.body["error_description"], code=code)
        self.http_status = self.oauth.status

    @property
    def status(self) -> int:
        return self.oauth.status

    @property
    def body(self) -> dict[str, str]:
        return self.oauth.body

    def __str__(self) -> str:
        return self.code


class ConsentRefused(ServiceError):
    """A person's step in the consent flow was refused; `code` says why (request_not_found, request_already_decided,
    forbidden, locked_out, no_scope, too_many_grants)."""

    STATUS = {
        "request_not_found": 404, "request_already_decided": 409, "forbidden": 403, "locked_out": 429,
        "no_scope": 422, "too_many_grants": 409,
    }

    def __init__(self, code: str) -> None:
        super().__init__(code.replace("_", " "), code=code)
        self.http_status = self.STATUS.get(code, 400)


@dataclass(frozen=True)
class AuthorizeStarted:
    request_id: str
    user_code_display: str
    poll_secret: str
    browser_binding_value: str
    expires_at: datetime
    client_name: str


@dataclass(frozen=True)
class AuthorizeRefused:
    redirectable: bool
    error: str
    redirect_to: str | None


@dataclass(frozen=True)
class PollState:
    # pending | approved | denied | expired | done. `approved` without a redirect: the approving browser was handed it;
    # `done`: the app has redeemed what that browser delivered.
    status: str
    redirect_to: str | None = None


@dataclass(frozen=True)
class Approved:
    grant: GrantRecord
    # The way back to the client, only for the browser that opened the authorize page.
    redirect_to: str | None = None


@dataclass(frozen=True)
class ConsentView:
    request_id: str
    client_name: str
    redirect_host: str
    scopes: list[str]
    resource: str
    same_browser: bool
    expires_at: datetime


@dataclass(frozen=True)
class TokenResponse:
    access_token: str
    refresh_token: str
    expires_in: int
    scope: str
    token_type: str = "Bearer"


class FailureCounter:
    """Failures per key inside a sliding window, in this process only (each API replica counts for itself, so the
    effective limit is the limit times the replica count; docs/mcp-control.md says so). The clock is injectable."""

    def __init__(self, *, limit: int, window_seconds: int, clock: Callable[[], Any]) -> None:
        self._limit = limit
        self._window = timedelta(seconds=window_seconds)
        self._clock = clock
        self._seen: dict[str, deque[datetime]] = {}

    def _live(self, key: str) -> deque[datetime]:
        seen = self._seen.setdefault(key, deque())
        edge = self._clock() - self._window
        while seen and seen[0] <= edge:
            seen.popleft()
        if not seen:
            self._seen.pop(key, None)
            return deque()
        return seen

    def fail(self, key: str) -> None:
        self._live(key)
        self._seen.setdefault(key, deque()).append(self._clock())

    def locked(self, key: str) -> bool:
        return len(self._live(key)) >= self._limit


def _refused_field(field: str, message: str) -> InvalidInput:
    """A 422 in the shape of the framework's own, so a form can put the message by its field."""
    return InvalidInput(message, detail_object=[{"loc": ["body", field], "msg": message, "type": "value_error"}])


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _redirect(base: str, **query: str | None) -> str:
    joiner = "&" if "?" in base else "?"
    return base + joiner + urlencode({k: v for k, v in query.items() if v is not None})


def _same(secret: str, expected_hash: str) -> bool:
    return hmac.compare_digest(tokens.sha256_hex(secret), expected_hash)


class McpOAuthService:
    def __init__(
        self, store: McpOAuthStore, keys: ApiKeyStore, authz: AuthzService, audit: AuditStore,
        settings: McpOAuthSettings, *, clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._store = store
        self._keys = keys
        self._authz = authz
        self._audit = audit
        self._settings = settings
        self._clock = clock
        self._wrong = FailureCounter(limit=WRONG_CODE_LIMIT, window_seconds=WRONG_CODE_WINDOW_SECONDS, clock=clock)

    # ------------------------------------------------------------------------------------------------ plumbing

    @staticmethod
    async def _t(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        return await asyncio.to_thread(lambda: fn(*args, **kwargs))

    def _issuer(self) -> str:
        return self._settings.issuer

    async def _record(self, entry: AuditEntry) -> None:
        try:
            await self._t(self._audit.record, entry)
        except Exception:  # noqa: BLE001 - an audit write never fails the flow it records
            log.exception("mcp oauth audit write failed (%s)", entry.action)

    def _grant_entry(
        self, grant: GrantRecord, action: str, *, actor_kind: str, actor_subject: str, outcome: str = "success",
        on_behalf_of: str | None = None, **detail: Any,
    ) -> AuditEntry:
        return AuditEntry(
            tenant_id=grant.tenant_id, actor_kind=actor_kind, actor_subject=actor_subject, action=action,
            outcome=outcome, on_behalf_of=on_behalf_of, resource_kind="oauth_grant", resource_id=grant.id,
            detail={"grant": grant.id, "client": grant.client_id, **detail},
        )

    # ------------------------------------------------------------------------------------------------ authorize

    async def begin_authorize(self, params: AuthorizeParams) -> AuthorizeStarted | AuthorizeRefused:
        settings, now = self._settings, self._clock()
        client = await self._t(self._store.get_client, params.client_id) if params.client_id else None
        if client is None or not client.enabled:
            log.info("mcp oauth authorize refused: unknown_client")
            return AuthorizeRefused(redirectable=False, error="invalid_request", redirect_to=None)
        decision = validate(
            params, client_redirect_uris=client.redirect_uris, client_allowed_scopes=client.allowed_scopes,
            operator_cap=settings.max_scopes, expected_resource=settings.resource,
            loopback_allowed=client.loopback_allowed,
        )
        if not decision.ok:
            # The audit log is per tenant and nobody has signed in yet: the reason code is logged, nothing else.
            log.info("mcp oauth authorize refused: %s", decision.error)
            target = None
            if decision.redirectable and params.redirect_uri:
                target = _redirect(params.redirect_uri, error=decision.error, state=params.state, iss=self._issuer())
            return AuthorizeRefused(redirectable=decision.redirectable, error=decision.error or "invalid_request", redirect_to=target)
        poll_secret, binding = tokens.new_secret(), tokens.new_secret()
        expires_at = now + timedelta(seconds=settings.user_code_seconds)
        for _ in range(8):
            code = user_code.new_code()
            try:
                request_id = await self._t(
                    self._store.create_request, client_id=client.id, redirect_uri=params.redirect_uri or "",
                    state=params.state, code_challenge=params.code_challenge or "", resource=params.resource or "",
                    scopes=decision.scopes, user_code_hash=user_code.hash_of(code),
                    poll_secret_hash=tokens.sha256_hex(poll_secret), browser_binding_hash=tokens.sha256_hex(binding),
                    expires_at=expires_at, now=now,
                )
            except UserCodeCollision:
                continue
            return AuthorizeStarted(
                request_id=request_id, user_code_display=user_code.display(code), poll_secret=poll_secret,
                browser_binding_value=binding, expires_at=expires_at, client_name=client.name,
            )
        raise Unavailable("could not draw a free code; try again", code="unavailable")

    async def poll(self, request_id: str, poll_secret: str) -> PollState:
        now = self._clock()
        request = await self._t(self._store.get_request, request_id)
        # An unknown request and a wrong secret look the same: expired.
        if request is None or not _same(poll_secret, request.poll_secret_hash):
            return PollState("expired")
        if await self._client_of(request) is None:
            return PollState("expired")
        if request.status == "pending":
            if request.expires_at <= now:
                await self._t(self._store.expire_request, request_id, now)
                return PollState("expired")
            return PollState("pending")
        if request.status == "denied":
            return PollState("denied", self._back(request, error="access_denied"))
        if request.status != "approved" or request.tenant_id is None or request.grant_id is None:
            return PollState("expired")
        grant = await self._t(self._store.get_grant, request.tenant_id, request.grant_id)
        handed_over = grant is not None and grant.consent.get("same_browser") is True
        code = tokens.new_secret()
        issued = await self._t(
            self._store.issue_code_for_request, request_id, tokens.sha256_hex(code), now + timedelta(seconds=CODE_SECONDS),
            keep_live_at=now if handed_over else None,
        )
        if issued is None:
            return PollState("approved")
        if not issued:
            return PollState("done" if handed_over else "expired")
        return PollState("approved", self._back(request, code=code))

    async def _client_of(self, request: RequestRecord) -> ClientRecord | None:
        """The request's client, while it still lists the redirect URI the request named: nothing is approved for, or
        sent to, an address that was removed."""
        client = await self._t(self._store.get_client, request.client_id)
        return client if client is not None and request.redirect_uri in client.redirect_uris else None

    def _back(self, request: RequestRecord, **query: str) -> str:
        """The redirect to the client for this request: its registered URI with `query`, its `state` and `iss`."""
        return _redirect(request.redirect_uri, **query, state=request.state, iss=self._issuer())

    # ------------------------------------------------------------------------------------------------ consent

    async def _require_approver(self, person: Principal) -> None:
        """A signed-in person who may write in the tenant (editor or admin)."""
        if person.kind != "user" or not person.sign_in.personal_api_keys:
            raise ConsentRefused("forbidden")
        try:
            allowed = (await self._authz.check(person, "write", ResourceRef("tenant", None, person.tenant_id))).allowed
        except PolicyUnavailable:
            raise Unavailable("Authorization could not be checked; try again", code="unavailable") from None
        if not allowed:
            raise ConsentRefused("forbidden")

    def _fail(self, person: Principal, address: str) -> None:
        self._wrong.fail(f"person:{person.tenant_id}:{person.subject}")
        self._wrong.fail(f"address:{address}")

    def _is_locked(self, person: Principal, address: str) -> bool:
        return self._wrong.locked(f"person:{person.tenant_id}:{person.subject}") or self._wrong.locked(f"address:{address}")

    async def lookup_for_consent(
        self, entered_code: str | None, *, person: Principal, address: str, request_id: str | None = None,
        browser_cookie: str | None = None,
    ) -> ConsentView:
        """The request a person is about to approve, found by the code they typed (or, from the browser that started
        it, by its id). A wrong guess is counted per person and per address; ten lock both for fifteen minutes."""
        await self._require_approver(person)
        if self._is_locked(person, address):
            raise ConsentRefused("locked_out")
        now = self._clock()
        binding = None if browser_cookie is None else tokens.sha256_hex(browser_cookie)
        request = None
        if request_id is not None:
            request = await self._t(self._store.get_request, request_id)
            if request is not None and not (
                request.status == "pending" and request.expires_at > now and binding is not None
                and request.browser_binding_hash is not None and hmac.compare_digest(binding, request.browser_binding_hash)
            ):
                await self._t(self._store.count_wrong_attempt, request_id, now)
                request = None
        else:
            code = user_code.normalise(entered_code or "")
            if code is not None:
                request = await self._t(self._store.find_pending_by_code_hash, user_code.hash_of(code), now)
        if request is None:
            self._fail(person, address)
            raise ConsentRefused("request_not_found")
        client = await self._client_of(request)
        if client is None or not client.enabled:
            raise ConsentRefused("request_not_found")
        same = bool(binding and request.browser_binding_hash and hmac.compare_digest(binding, request.browser_binding_hash))
        return ConsentView(
            request_id=request.id, client_name=client.name, redirect_host=urlsplit(request.redirect_uri).hostname or "",
            scopes=sorted(cap_scopes(cap_scopes(request.scopes, self._settings.max_scopes), client_cap(client.allowed_scopes))),
            resource=request.resource,
            same_browser=same, expires_at=request.expires_at,
        )

    async def browser_matches(self, request_id: str, browser_cookie: str | None) -> bool:
        """Whether this browser is the one that opened the authorize page of the request (its cookie, hashed)."""
        if not browser_cookie:
            return False
        request = await self._t(self._store.get_request, request_id)
        return bool(
            request is not None and request.browser_binding_hash
            and hmac.compare_digest(tokens.sha256_hex(browser_cookie), request.browser_binding_hash)
        )

    async def approve(
        self, request_id: str, *, person: Principal, ticked_scopes: frozenset[str], same_browser: bool
    ) -> Approved:
        """`same_browser` is the caller's finding from the authorize page's cookie (`browser_matches`): only then is the
        code made now and the redirect returned."""
        await self._require_approver(person)
        now, settings = self._clock(), self._settings
        request = await self._t(self._store.get_request, request_id)
        if request is None:
            raise ConsentRefused("request_not_found")
        if request.status in ("approved", "denied"):
            raise ConsentRefused("request_already_decided")
        if request.status != "pending" or request.expires_at <= now:
            raise ConsentRefused("request_not_found")
        client = await self._client_of(request)
        if client is None or not client.enabled:
            raise ConsentRefused("request_not_found")
        chosen = frozenset(ticked_scopes) & request.scopes & settings.max_scopes & client_cap(client.allowed_scopes)
        if not chosen:
            raise ConsentRefused("no_scope")
        scopes = chosen | {"mcp"}  # `mcp` is how a token passes the door; it is never shown as a choice
        display = str(person.extra.get("email") or person.subject)
        consent = {
            "scopes": sorted(scopes), "same_browser": same_browser, "redirect_host": urlsplit(request.redirect_uri).hostname,
            "resource": request.resource,
        }

        def audit(grant: GrantRecord) -> AuditEntry:
            return self._grant_entry(
                grant, "mcp.oauth.consent.granted", actor_kind="user", actor_subject=person.subject,
                scope=" ".join(sorted(scopes)), same_browser=same_browser,
            )

        code = tokens.new_secret() if same_browser else None
        try:
            grant = await self._t(
                self._store.approve_with_grant, request_id=request_id, tenant_id=person.tenant_id,
                subject=person.subject, display_name=display, scopes=scopes,
                grant_expires_at=now + timedelta(days=settings.grant_max_days), consent=consent, key_store=self._keys,
                key_name=f"{client.name} ({display})"[:KEY_NAME_LIMIT], now=now, max_grants=settings.max_grants_per_tenant,
                audit=audit, code_hash=None if code is None else tokens.sha256_hex(code),
                code_expires_at=None if code is None else now + timedelta(seconds=CODE_SECONDS),
            )
        except RequestNotClaimable as refusal:
            raise ConsentRefused(refusal.code) from None
        except TooManyGrants:
            raise ConsentRefused("too_many_grants") from None
        return Approved(grant, None if code is None else self._back(request, code=code))

    async def deny(self, request_id: str, *, person: Principal, same_browser: bool = False) -> str | None:
        """Refuse the request. In the browser that opened the authorize page, the `access_denied` redirect to take."""
        if person.kind != "user" or not person.sign_in.personal_api_keys:
            raise ConsentRefused("forbidden")
        if not await self._t(self._store.deny_request, request_id, self._clock()):
            raise ConsentRefused("request_not_found")
        await self._record(AuditEntry(
            tenant_id=person.tenant_id, actor_kind="user", actor_subject=person.subject, action="mcp.oauth.consent.denied",
            outcome="success", resource_kind="oauth_request", resource_id=request_id, detail={},
        ))
        request = await self._t(self._store.get_request, request_id) if same_browser else None
        if request is None or await self._client_of(request) is None:
            return None
        return self._back(request, error="access_denied")

    # ------------------------------------------------------------------------------------------------ token endpoint

    async def _authenticate_client(
        self, form: Mapping[str, str], basic_auth: tuple[str, str] | None
    ) -> ClientRecord:
        client_id = basic_auth[0] if basic_auth else form.get("client_id")
        client = await self._t(self._store.get_client, client_id) if client_id else None
        if client is None or not client.enabled:
            raise OAuthProtocolError("invalid_client")
        if client.token_endpoint_auth_method in SECRET_METHODS:
            secret = basic_auth[1] if basic_auth else form.get("client_secret")
            if not secret or not client.client_secret_hash or not _same(secret, client.client_secret_hash):
                raise OAuthProtocolError("invalid_client")
        return client

    def _lifetimes(self, now: datetime, grant: GrantRecord) -> tuple[datetime, datetime]:
        s = self._settings
        return (
            min(now + timedelta(seconds=s.access_token_seconds), grant.expires_at),
            min(now + timedelta(days=s.refresh_idle_days), grant.expires_at),
        )

    @staticmethod
    def _scope_text(grant: GrantRecord) -> str:
        return " ".join(sorted(grant.scopes - {"mcp"}))

    async def exchange(
        self, form: Mapping[str, str], *, basic_auth: tuple[str, str] | None = None
    ) -> TokenResponse:
        grant_type = form.get("grant_type")
        if grant_type not in ("authorization_code", "refresh_token"):
            raise OAuthProtocolError("unsupported_grant_type")
        client = await self._authenticate_client(form, basic_auth)
        resource = form.get("resource")
        if resource is not None and resource != self._settings.resource:
            raise OAuthProtocolError("invalid_target")
        if grant_type == "authorization_code":
            return await self._from_code(form, client)
        return await self._from_refresh(form, client)

    async def _from_code(self, form: Mapping[str, str], client: ClientRecord) -> TokenResponse:
        now = self._clock()
        code, verifier = form.get("code"), form.get("code_verifier")
        if not code or not verifier:
            raise OAuthProtocolError("invalid_request")
        row = await self._t(self._store.redeem_code, tokens.sha256_hex(code), now)
        if row is None:
            raise OAuthProtocolError("invalid_grant")
        if row.replay:
            revoked = await self._t(self._store.revoke_grant, row.tenant_id, row.grant_id, "oauth_server", "code_replay", now)
            if revoked is not None:
                await self._record(self._grant_entry(
                    revoked, "mcp.oauth.code.replay", actor_kind="oauth_client", actor_subject=client.id,
                    outcome="denied",
                ))
            raise OAuthProtocolError("invalid_grant")
        if (
            row.client_id != client.id or form.get("redirect_uri") != row.redirect_uri
            or row.redirect_uri not in client.redirect_uris
            or not pkce.verify_s256(verifier, row.code_challenge)
        ):
            raise OAuthProtocolError("invalid_grant")
        grant = await self._t(self._store.get_grant, row.tenant_id, row.grant_id)
        if grant is None or not grant.active(now):
            raise OAuthProtocolError("invalid_grant")
        access, refresh = tokens.new_access_token(), tokens.new_refresh_token()
        access_expires, refresh_expires = self._lifetimes(now, grant)
        await self._t(
            self._store.issue_tokens, tenant_id=grant.tenant_id, grant_id=grant.id, resource=row.resource,
            access_hash=tokens.sha256_hex(access), access_expires_at=access_expires,
            refresh_hash=tokens.sha256_hex(refresh), refresh_expires_at=refresh_expires,
        )
        await self._t(self._store.purge_expired, now)
        await self._record(self._grant_entry(
            grant, "mcp.oauth.token.issue", actor_kind="oauth_client", actor_subject=client.id, on_behalf_of=grant.subject,
        ))
        return TokenResponse(access, refresh, int((access_expires - now).total_seconds()), self._scope_text(grant))

    async def _from_refresh(self, form: Mapping[str, str], client: ClientRecord) -> TokenResponse:
        now = self._clock()
        presented = form.get("refresh_token") or ""
        if not tokens.looks_like_refresh_token(presented):
            raise OAuthProtocolError("invalid_grant")
        old_hash = tokens.sha256_hex(presented)
        found = await self._t(self._store.lookup_refresh, old_hash)
        if found is None:
            raise OAuthProtocolError("invalid_grant")
        grant = await self._t(self._store.get_grant, found.tenant_id, found.grant_id)
        if grant is None or grant.client_id != client.id or not grant.active(now):
            raise OAuthProtocolError("invalid_grant")
        access, refresh = tokens.new_access_token(), tokens.new_refresh_token()
        access_expires, refresh_expires = self._lifetimes(now, grant)
        rotated = await self._t(
            self._store.rotate_refresh, old_hash=old_hash, new_access_hash=tokens.sha256_hex(access),
            new_refresh_hash=tokens.sha256_hex(refresh), now=now, access_expires_at=access_expires,
            refresh_expires_at=refresh_expires,
        )
        if isinstance(rotated, RefreshReplay):
            within = now - rotated.rotated_at <= timedelta(seconds=REFRESH_REPLAY_GRACE_SECONDS)
            if not within:
                await self._t(self._store.revoke_grant, grant.tenant_id, grant.id, "oauth_server", "refresh_replay", now)
            await self._record(self._grant_entry(
                grant, "mcp.oauth.refresh.replay", actor_kind="oauth_client", actor_subject=client.id, outcome="denied",
                within_grace=within,
            ))
            raise OAuthProtocolError("invalid_grant")
        if rotated is None:
            raise OAuthProtocolError("invalid_grant")
        await self._t(self._store.purge_expired, now)
        await self._record(self._grant_entry(
            grant, "mcp.oauth.token.refresh", actor_kind="oauth_client", actor_subject=client.id, on_behalf_of=grant.subject,
        ))
        return TokenResponse(access, refresh, int((access_expires - now).total_seconds()), self._scope_text(grant))

    async def revoke(self, token: str) -> None:
        """RFC 7009: always succeeds. A token of either kind ends its grant: a client that gives one up is done."""
        now = self._clock()
        if not (tokens.looks_like_access_token(token) or tokens.looks_like_refresh_token(token)):
            return
        record = await self._t(self._store.revoke_token, tokens.sha256_hex(token), now)
        if record is None:
            return
        grant = await self._t(
            self._store.revoke_grant, record.tenant_id, record.grant_id, "oauth_server", "token_revoked", now
        )
        if grant is not None:
            await self._record(self._grant_entry(
                grant, "mcp.oauth.revoke", actor_kind="oauth_client", actor_subject=grant.client_id,
            ))

    # ------------------------------------------------------------------------------------------------ grants

    @staticmethod
    def _require_person(person: Principal) -> None:
        if person.kind != "user" or not person.sign_in.personal_api_keys:
            raise Forbidden("Connections belong to a signed-in person.", code="not_a_person")

    async def _is_tenant_admin(self, person: Principal) -> bool:
        try:
            return (await self._authz.check(person, "create", ResourceRef("api_key", None, person.tenant_id))).allowed
        except PolicyUnavailable:
            raise Unavailable("Authorization could not be checked; try again", code="unavailable") from None

    async def list_my_grants(self, person: Principal) -> list[GrantRecord]:
        self._require_person(person)
        return await self._t(self._store.list_grants, person.tenant_id, subject=person.subject)

    async def list_grants(self, person: Principal) -> list[GrantRecord]:
        """Every grant of the tenant: an admin's view."""
        self._require_person(person)
        if not await self._is_tenant_admin(person):
            raise Forbidden("not allowed", code="forbidden")
        return await self._t(self._store.list_grants, person.tenant_id)

    async def client_names(self, grants: list[GrantRecord]) -> dict[str, str]:
        """The display name of each client the grants name (a client is a platform record, so one read serves a list)."""
        if not grants:
            return {}
        wanted = {g.client_id for g in grants}
        clients = await self._t(self._store.list_clients, include_deleted=True)
        return {c.id: c.name for c in clients if c.id in wanted}

    async def revoke_grant(self, person: Principal, grant_id: str, reason: str | None = None) -> GrantRecord:
        """The owner of a connection, or an admin of the tenant, ends it: the grant, its backing key and its tokens.
        Without a `reason` the record says who ended it: its owner or an admin."""
        self._require_person(person)
        grant = await self._t(self._store.get_grant, person.tenant_id, grant_id)
        if grant is None:
            raise NotFound("not found")
        owner = grant.subject == person.subject
        if not owner and not await self._is_tenant_admin(person):
            raise NotFound("not found")
        if not reason:
            reason = "revoked by its owner" if owner else "revoked by an admin"
        done = await self._t(
            self._store.revoke_grant, person.tenant_id, grant_id, person.subject, reason[:200], self._clock(),
            lambda g: self._grant_entry(
                g, "mcp.oauth.grant.revoke", actor_kind="user", actor_subject=person.subject, reason="revoked_by_person",
            ),
        )
        if done is None:
            raise NotFound("not found")
        return done

    # ------------------------------------------------------------------------------------------------ clients

    def _require_client_admin(self, person: Principal) -> None:
        self._require_person(person)
        if person.subject not in self._settings.client_admins:
            raise Forbidden("not allowed", code="forbidden")

    async def _require_client_admin_and_tenant_admin(self, person: Principal) -> None:
        self._require_client_admin(person)
        if not await self._is_tenant_admin(person):
            raise Forbidden("not allowed", code="forbidden")

    async def list_clients(self, person: Principal) -> list[ClientRecord]:
        await self._require_client_admin_and_tenant_admin(person)
        return await self._t(self._store.list_clients)

    def _check_client_fields(
        self, *, name: str | None, redirect_uris: list[str] | None, allowed_scopes: list[str] | None,
        loopback_allowed: bool,
    ) -> None:
        """What registration and an edit both require of a field that is given."""
        if name is not None and not name.strip():
            raise _refused_field("name", "give the client a name")
        for uri in redirect_uris or ():
            parts = urlsplit(uri)
            local = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1") and loopback_allowed
            if parts.fragment or not parts.hostname or not (parts.scheme == "https" or local):
                raise _refused_field(
                    "redirect_uris",
                    "every redirect URI must be https (or loopback http when loopback is allowed), without a fragment",
                )
        scopes, cap = set(allowed_scopes or ()), self._settings.max_scopes
        if scopes - KNOWN_CLIENT_SCOPES:
            raise _refused_field("allowed_scopes", f"unknown scope; known: {', '.join(sorted(KNOWN_CLIENT_SCOPES))}")
        if scopes - cap:
            raise _refused_field(
                "allowed_scopes",
                f"this platform does not grant {', '.join(sorted(scopes - cap))}; "
                f"EAP_MCP_OAUTH_MAX_SCOPES allows {', '.join(sorted(cap))}",
            )

    @staticmethod
    def _client_entry(person: Principal, client: ClientRecord, action: str, **detail: Any) -> AuditEntry:
        return AuditEntry(
            tenant_id=person.tenant_id, actor_kind="user", actor_subject=person.subject, action=action,
            outcome="success", resource_kind="oauth_client", resource_id=client.id,
            detail={"client": client.id, **detail},
        )

    async def create_client(
        self, person: Principal, *, name: str, redirect_uris: list[str], auth_method: str, allowed_scopes: list[str],
        loopback_allowed: bool = False,
    ) -> tuple[ClientRecord, str | None]:
        """The client and, for a confidential one, its secret (shown once, stored only as a hash)."""
        await self._require_client_admin_and_tenant_admin(person)
        self._check_client_fields(
            name=name, redirect_uris=redirect_uris, allowed_scopes=allowed_scopes, loopback_allowed=loopback_allowed
        )
        secret = tokens.new_secret() if auth_method in SECRET_METHODS else None
        try:
            record = await self._t(
                self._store.create_client, name=name, redirect_uris=redirect_uris, auth_method=auth_method,
                client_secret_hash=None if secret is None else tokens.sha256_hex(secret), allowed_scopes=allowed_scopes,
                loopback_allowed=loopback_allowed,
            )
        except ValueError as error:
            raise InvalidInput(str(error)) from None
        await self._record(self._client_entry(person, record, "mcp.oauth.client.create", name=record.name))
        return record, secret

    async def update_client(
        self, person: Principal, client_id: str, *, name: str | None = None, redirect_uris: list[str] | None = None,
        allowed_scopes: list[str] | None = None, enabled: bool | None = None,
    ) -> ClientRecord:
        """Change the given fields of a client; its id, authentication method and secret stay. What it does to the
        client's requests and connections is read from the client when they are used."""
        await self._require_client_admin_and_tenant_admin(person)
        current = await self._t(self._store.get_client, client_id)
        if current is None:
            raise NotFound("not found")
        self._check_client_fields(
            name=name, redirect_uris=redirect_uris, allowed_scopes=allowed_scopes,
            loopback_allowed=current.loopback_allowed,
        )

        def audit(before: ClientRecord, after: ClientRecord) -> list[AuditEntry]:
            entries = []
            if enabled is not None:
                action = "mcp.oauth.client.enable" if enabled else "mcp.oauth.client.disable"
                entries.append(self._client_entry(person, after, action))
            changed = [f for f in ("name", "redirect_uris", "allowed_scopes") if getattr(before, f) != getattr(after, f)]
            if changed:
                detail: dict[str, Any] = {"changed": " ".join(changed)}
                if "name" in changed:
                    detail["name"] = after.name
                if "redirect_uris" in changed:
                    detail["previous_redirect_uris"] = " ".join(before.redirect_uris)
                    detail["redirect_uris"] = " ".join(after.redirect_uris)
                if "allowed_scopes" in changed:
                    detail["scope"] = " ".join(sorted(after.allowed_scopes))
                entries.append(self._client_entry(person, after, "mcp.oauth.client.update", **detail))
            return entries

        record = await self._t(
            self._store.update_client, client_id, name=name, redirect_uris=redirect_uris,
            allowed_scopes=allowed_scopes, enabled=enabled, audit=audit,
        )
        if record is None:
            raise NotFound("not found")
        return record

    async def active_connections(self) -> dict[str, int]:
        """Live connections per client, over every tenant: what disabling or deleting one stops."""
        return await self._t(self._store.count_active_grants_by_client, self._clock())

    async def delete_client(self, person: Principal, client_id: str) -> None:
        """Remove a client for good: every connection of it ends as an admin's revoke ends one, its pending requests
        expire, and its id is refused from then on. Disabling is the change that can be undone."""
        await self._require_client_admin_and_tenant_admin(person)

        def audit(client: ClientRecord, ended: list[GrantRecord]) -> list[AuditEntry]:
            revoked = [
                self._grant_entry(
                    grant, "mcp.oauth.grant.revoke", actor_kind="user", actor_subject=person.subject,
                    reason="client_deleted",
                )
                for grant in ended
            ]
            deleted = self._client_entry(person, client, "mcp.oauth.client.delete", name=client.name, count=len(ended))
            return [*revoked, deleted]

        ended = await self._t(
            self._store.delete_client, client_id, revoked_by=person.subject, reason="its client was deleted",
            now=self._clock(), audit=audit,
        )
        if ended is None:
            raise NotFound("not found")
