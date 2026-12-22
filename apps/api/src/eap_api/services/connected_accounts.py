"""Connected accounts (docs/design/connected-accounts.md): each person connects their own account at a provider.

- `AppService`: a tenant's OAuth clients and apps (admins), and what admins may see and end of a member's connections;
- `MyAccountsService`: a person's own connections, the connect flow and disconnect. A person only, always their own;
- `ConnectCallbackService`: the provider's redirect, which takes no platform credential and connects nothing;
- `AccountMaintenance`: revocation retries, pruning and disconnecting people who left.

Nothing here logs, audits or answers a token, code, ticket or state, and an account's address is answered to its owner
alone. Audit rows name an account by its row id."""

from __future__ import annotations

import hmac
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import anyio
from eap_connected_accounts import (
    DIRECTORY,
    PROVIDERS,
    AccountUnavailable,
    OAuthClient,
    OAuthError,
    ProviderDefinition,
    TokenBroker,
    digest,
    new_pkce,
    new_secret,
)
from eap_connected_accounts.oauth import HttpFactory
from eap_iam import EXTRA_DEV_BEARER, MembershipSource, Principal
from eap_iam.config import MODE_DEV, auth_mode
from eap_observability.redaction import log_failure
from eap_run_store import AuditEntry, AuditStore
from eap_run_store.connected_accounts import (
    AccountRecord,
    AccountRevoking,
    AppConflict,
    AppGone,
    AppRecord,
    ClientIdChanged,
    ConnectedAccountStore,
    OAuthClientRecord,
)
from eap_run_store.revisions import RevisionMismatch
from eap_schemas.secrets import is_secret_ref
from pydantic import BaseModel, ConfigDict, Field

from eap_api.account_settings import redirect_uri, return_urls
from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.services.connections import parse_body, parse_uuid
from eap_api.services.errors import Conflict, Forbidden, InvalidInput, NotFound, Unavailable
from eap_api.services.revision_conflict import stale_revision

log = logging.getLogger("eap_api.connected_accounts")

FLOW_TTL = timedelta(minutes=10)
FLOW_KEEP = timedelta(days=1)
NOT_MEMBER_GRACE = timedelta(hours=24)
NOT_A_PERSON = "Connected accounts belong to a person. Sign in yourself to manage them."


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------------------------------------- request bodies


class ClientPut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: Annotated[str, Field(min_length=1, max_length=500)]
    client_secret_ref: Annotated[str, Field(min_length=1, max_length=200)]
    capabilities: list[str] | None = None
    confirm_new_client: bool = False


class AppCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    directory_id: Annotated[str, Field(min_length=1, max_length=64)]
    slug: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")] | None = None
    title: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    capabilities: Annotated[list[str], Field(min_length=1)] | None = None
    bot_access: Annotated[str, Field(pattern=r"^(admin|any_owner)$")] = "admin"


class AppPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    capabilities: Annotated[list[str], Field(min_length=1)] | None = None
    bot_access: Annotated[str, Field(pattern=r"^(admin|any_owner)$")] | None = None
    enabled: bool | None = None


class ConnectStart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    return_to: Annotated[str, Field(min_length=1, max_length=32)]
    another_account: bool = False


class ConnectComplete(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket: Annotated[str, Field(min_length=1, max_length=200)]


class DisconnectApp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    also_ends: Annotated[list[str], Field(max_length=50)] = Field(default_factory=list)


# ------------------------------------------------------------------------------------------------- shared


def _released(definition: ProviderDefinition) -> list[str]:
    return [c.id for c in definition.capabilities.values() if c.released]


def _capability_views(definition: ProviderDefinition, ids: Sequence[str]) -> list[dict[str, str]]:
    return [
        {"id": c.id, "title": c.title, "kind": c.kind}
        for c in (definition.capabilities.get(i) for i in ids) if c is not None
    ]


def _check_capabilities(asked: Sequence[str], allowed: Sequence[str]) -> list[str]:
    beyond = [c for c in asked if c not in allowed]
    if beyond:
        raise InvalidInput("a capability is not available for this provider or app", code="capability_unavailable")
    return list(dict.fromkeys(asked))


@dataclass(frozen=True)
class Actor:
    kind: str
    subject: str
    on_behalf_of: str | None = None


PLATFORM = Actor("system", "platform")


class _Recorder:
    """The audit rows of this feature: actor, action, row ids, app, provider and capabilities. Never a value."""

    def __init__(self, audit: AuditStore) -> None:
        self._audit = audit

    def write(
        self, tenant_id: str, actor: Actor, action: str, kind: str, resource_id: str, **detail: str
    ) -> None:
        try:
            self._audit.record(AuditEntry(
                tenant_id=tenant_id, actor_kind=actor.kind, actor_subject=actor.subject,
                on_behalf_of=actor.on_behalf_of, action=action, outcome="success", resource_kind=kind,
                resource_id=resource_id, detail={k: v for k, v in detail.items() if v} or None,
            ))
        except Exception as exc:  # noqa: BLE001 - the change happened; its row is not logged (it names people)
            log_failure(log, "connected accounts audit write failed", exc, code="audit_write_failed", action=action)


class Accounts:
    """What the services share: the store, the token broker over it, and the audit rows."""

    def __init__(
        self, store: ConnectedAccountStore, audit: AuditStore, *, http: HttpFactory | None = None, clock: Any = None
    ) -> None:
        self.store = store
        self.http = http
        self.record = _Recorder(audit)
        self.clock = clock
        self.broker = TokenBroker(store, http=http, clock=clock, on_event=self._event)

    def now(self) -> datetime:
        return self.clock.now() if self.clock is not None else _now()

    def _event(self, event: str, tenant_id: str, account_id: str, provider: str) -> None:
        account = self.store.get_account(tenant_id, account_id)
        actor = Actor(PLATFORM.kind, PLATFORM.subject, account.subject if account else None)
        self.record.write(
            tenant_id, actor, f"connected_account.{event}", "connected_account", account_id, provider=provider
        )

    def require_key(self) -> None:
        if self.store.ring is None:
            raise Unavailable("the platform key (EAP_SECRETS_KEY) is not set", code="unavailable")

    async def disconnect(self, tenant_id: str, account_id: str, actor: Actor, provider: str, reason: str = "") -> bool:
        """Disconnect one account. False when the provider could not be told yet (retried later)."""
        done = await self.broker.disconnect(tenant_id, account_id)
        await anyio.to_thread.run_sync(
            lambda: self.record.write(
                tenant_id, actor, "connected_account.disconnect", "connected_account", account_id,
                provider=provider, reason=reason or ("revocation_pending" if not done else ""),
            )
        )
        return done


# ------------------------------------------------------------------------------------------------- admins


class AppService(AccessBound):
    """Clients and apps. Reading apps and the directory is the tenant's `read`; changing them, and ending a member's
    connections, needs a person who may `manage_connections` (members: `manage_members`)."""

    def __init__(
        self, accounts: Accounts, secret_names: Callable[[str], set[str]], access: Access | None = None,
        *, account_prefixes: Sequence[str] = (), connections_naming: Callable[[str, list[str]], dict[str, list[str]]],
    ) -> None:
        self._account_prefixes = tuple(account_prefixes)  # of the sign-ins whose people may hold accounts
        self._access = access
        self._accounts = accounts
        self._store = accounts.store
        self._secret_names = secret_names
        self._connections_naming = connections_naming  # SecretStore.connections_naming (names only)

    def _admin(self, action: str = "manage_connections") -> Actor:
        acl.require(self._access, action, "tenant", None)
        if self._access is None:
            return PLATFORM
        principal = self._access.principal
        require_person(principal)
        return Actor("user", principal.subject)

    def _ready(self, clients: Mapping[str, OAuthClientRecord], names: set[str], app: AppRecord) -> bool:
        client = clients.get(app.provider or "")
        return (
            client is not None and client.broken_code is None
            and (is_secret_ref(client.client_secret_ref) or "") in names
        )

    def _views(self, tenant_id: str, apps: Sequence[AppRecord]) -> list[dict[str, Any]]:
        clients = {c.provider: c for c in self._store.list_clients(tenant_id)}
        names = self._secret_names(tenant_id)
        views = []
        for app in apps:
            definition = PROVIDERS.get(app.provider or "")
            views.append({
                "slug": app.slug, "title": app.title, "summary": app.summary, "kind": app.kind,
                "provider": app.provider, "directory_id": app.directory_id, "bot_access": app.bot_access,
                "enabled": app.enabled, "revision": app.revision,
                "capabilities": _capability_views(definition, app.capabilities) if definition else [],
                "configured": self._ready(clients, names, app),
            })
        return views

    def directory(self, tenant_id: str) -> dict[str, Any]:
        acl.require(self._access, "read", "tenant", None)
        return {"items": [
            {
                "id": entry.id, "title": entry.title, "summary": entry.summary, "provider": entry.provider,
                "capabilities": _capability_views(PROVIDERS[entry.provider], entry.capabilities),
            }
            for entry in DIRECTORY.values()
        ]}

    def list_apps(self, tenant_id: str) -> dict[str, Any]:
        acl.require(self._access, "read", "tenant", None)
        return {"items": self._views(tenant_id, self._store.list_apps(tenant_id))}

    def get_app(self, tenant_id: str, slug: str) -> dict[str, Any]:
        acl.require(self._access, "read", "tenant", None)
        found = self._store.get_app(tenant_id, slug)
        if found is None:
            raise _no_app()
        return self._views(tenant_id, [found])[0]

    def create_app(self, tenant_id: str, payload: Any) -> dict[str, Any]:
        actor = self._admin()
        body = parse_body(payload, AppCreate)
        entry = DIRECTORY.get(body.directory_id)
        if entry is None:
            raise InvalidInput("no such entry in the app directory", code="directory_entry_unknown")
        capabilities = _check_capabilities(body.capabilities or entry.capabilities, entry.capabilities)
        try:
            made = self._store.create_app(
                tenant_id, slug=body.slug or entry.id, title=body.title or entry.title, summary=entry.summary,
                provider=entry.provider, capabilities=capabilities, directory_id=entry.id, bot_access=body.bot_access,
            )
        except AppConflict:
            raise Conflict("an app with this slug exists", code="app_slug_conflict") from None
        self._accounts.record.write(
            tenant_id, actor, "integration_app.create", "integration_app", made.id, app=made.slug,
            provider=made.provider or "", capabilities=" ".join(made.capabilities),
        )
        return self._views(tenant_id, [made])[0]

    def update_app(self, tenant_id: str, slug: str, payload: Any, expected_revision: int | None) -> dict[str, Any]:
        actor = self._admin()
        body = parse_body(payload, AppPatch)
        found = self._store.get_app(tenant_id, slug)
        if found is None:
            raise _no_app()
        capabilities = None
        if body.capabilities is not None:
            entry = DIRECTORY.get(found.directory_id or "")
            capabilities = _check_capabilities(body.capabilities, entry.capabilities if entry else found.capabilities)
        try:
            changed = self._store.update_app(
                tenant_id, slug, expected_revision=expected_revision, title=body.title, capabilities=capabilities,
                bot_access=body.bot_access, enabled=body.enabled,
            )
        except RevisionMismatch:
            current = self._store.get_app(tenant_id, slug)
            if current is None:
                raise _no_app() from None
            raise stale_revision(expected_revision, self._views(tenant_id, [current])[0], current.revision) from None
        if changed is None:
            raise _no_app()
        self._accounts.record.write(
            tenant_id, actor, "integration_app.update", "integration_app", changed.id, app=slug,
            capabilities=" ".join(changed.capabilities), reason="" if changed.enabled else "disabled",
        )
        return self._views(tenant_id, [changed])[0]

    async def delete_app(self, tenant_id: str, slug: str) -> None:
        """Remove the app and its connections; accounts no other app uses are disconnected."""

        def remove() -> tuple[Actor, AppRecord, list[str]]:
            actor = self._admin()
            self._accounts.require_key()
            found = self._store.get_app(tenant_id, slug)
            orphans = None if found is None else self._store.delete_app(tenant_id, slug)
            if found is None or orphans is None:
                raise _no_app()
            self._accounts.record.write(
                tenant_id, actor, "integration_app.delete", "integration_app", found.id, app=slug,
                provider=found.provider or "",
            )
            return actor, found, orphans

        actor, app, orphans = await anyio.to_thread.run_sync(remove)
        for account_id in orphans:
            await self._accounts.disconnect(tenant_id, account_id, actor, app.provider or "", "app_removed")

    # -- OAuth clients ----------------------------------------------------------------------------------------------

    def _client_view(self, record: OAuthClientRecord | None) -> dict[str, Any] | None:
        if record is None:
            return None
        return {
            "provider": record.provider, "client_id": record.client_id,
            "client_secret_ref": record.client_secret_ref, "capabilities": record.capabilities,
            "broken_code": record.broken_code, "revision": record.revision,
            "updated_at": record.updated_at.isoformat(),
        }

    def providers(self, tenant_id: str) -> dict[str, Any]:
        """Every shipped provider with the tenant's client for it, for the admin page."""
        self._admin()
        clients = {c.provider: c for c in self._store.list_clients(tenant_id)}
        return {"items": [
            {
                "provider": d.id, "title": d.title, "redirect_uri": redirect_uri(),
                "capabilities": _capability_views(d, _released(d)),
                "client": self._client_view(clients.get(d.id)),
            }
            for d in PROVIDERS.values()
        ]}

    def put_client(self, tenant_id: str, provider: str, payload: Any, expected_revision: int | None) -> dict[str, Any]:
        actor = self._admin()
        definition = PROVIDERS.get(provider)
        if definition is None:
            raise NotFound("unknown provider", code="provider_unknown")
        body = parse_body(payload, ClientPut)
        name = is_secret_ref(body.client_secret_ref)
        if name is None:
            raise InvalidInput("client_secret_ref must be 'secret:<name>'", code="secret_ref_required")
        if name not in self._secret_names(tenant_id):
            raise InvalidInput("no secret with this name", code="secret_not_found")
        # The reference the client already has takes nothing new, so saving it again is never refused.
        current = self._store.get_client(tenant_id, provider)
        if current is None or current.client_secret_ref != body.client_secret_ref:
            if used_by := self._connections_naming(tenant_id, [name]).get(name):
                raise InvalidInput(
                    f"secret `{name}` is used by connection `{used_by[0]}`; an OAuth client needs a secret of its own",
                    code="secret_in_use",
                )
        released = _released(definition)
        capabilities = released if body.capabilities is None else _check_capabilities(body.capabilities, released)
        try:
            saved = self._store.put_client(
                tenant_id, provider, body.client_id, body.client_secret_ref, capabilities,
                confirm_new_client=body.confirm_new_client, expected_revision=expected_revision,
            )
        except ClientIdChanged as exc:
            raise Conflict(
                f"a new client id disconnects {exc.accounts} connected account(s): each person must connect again; "
                "send confirm_new_client to go on",
                code="client_change_confirm_required",
            ) from None
        except RevisionMismatch:
            current = self._store.get_client(tenant_id, provider)
            raise stale_revision(
                expected_revision, self._client_view(current), current.revision if current else 0
            ) from None
        self._accounts.record.write(
            tenant_id, actor, "oauth_client.put", "oauth_client", provider, provider=provider,
            capabilities=" ".join(saved.capabilities),
        )
        return self._client_view(saved) or {}

    # -- a member's connections -------------------------------------------------------------------------------------

    def member_connections(self, tenant_id: str, member_id: str) -> dict[str, Any]:
        """What an admin may see: app, status and dates. No account, address or capability."""
        self._admin("manage_members")
        slugs = {a.id: a.slug for a in self._store.list_apps(tenant_id)}
        return {"items": [
            {
                "app": slugs.get(c.app_id, ""), "status": c.account.status,
                "connected_at": c.connected_at.isoformat(),
                "last_used_at": c.account.last_used_at.isoformat() if c.account.last_used_at else None,
            }
            for subject in member_subjects(member_id, self._account_prefixes)
            for c in self._store.connections(tenant_id, subject)
        ]}

    async def disconnect_member(self, tenant_id: str, member_id: str) -> None:
        actor = await anyio.to_thread.run_sync(self._admin, "manage_members")
        subjects = member_subjects(member_id, self._account_prefixes)
        await disconnect_subjects(self._accounts, tenant_id, subjects, actor, "by_admin")


def member_subjects(member_id: str, prefixes: Sequence[str]) -> tuple[str, ...]:
    """The subjects a member id can be recorded under: a full subject (`<prefix><id>`) is itself; a bare id is tried as
    it is and under each of `prefixes`, as the identity plug-ins declare them."""
    if ":" in member_id:
        return (member_id,)
    return (member_id, *(f"{prefix}{member_id}" for prefix in prefixes))


async def disconnect_subjects(
    accounts: Accounts, tenant_id: str, subjects: Sequence[str], actor: Actor, reason: str
) -> None:
    accounts.require_key()
    for subject in subjects:
        for account_id in await anyio.to_thread.run_sync(accounts.store.account_ids_of, tenant_id, subject):
            account = await anyio.to_thread.run_sync(accounts.store.get_account, tenant_id, account_id)
            await accounts.disconnect(
                tenant_id, account_id, actor, account.provider if account else "", reason
            )


def require_person(principal: Principal) -> None:
    # The loopback dev bearer counts in development only (EAP_AUTH_MODE=dev).
    dev = bool(principal.extra.get(EXTRA_DEV_BEARER)) and auth_mode(os.environ) == MODE_DEV
    if principal.kind != "user" or not (principal.sign_in.connected_accounts or dev):
        raise Forbidden(NOT_A_PERSON, code="not_a_person")


def _no_app() -> NotFound:
    return NotFound("app not found", code="app_not_found")


def _no_account() -> NotFound:
    return NotFound("account not found", code="account_not_found")


# ------------------------------------------------------------------------------------------------- a person


class MyAccountsService(AccessBound):
    """A signed-in person's own connections. Every method acts for the caller and nobody else: another person's or
    tenant's id reads as not found."""

    def __init__(self, accounts: Accounts, access: Access) -> None:
        self._access = access
        self._accounts = accounts
        self._store = accounts.store

    def _me(self) -> tuple[str, str]:
        """(tenant, subject) of the caller, who must be a person and a member."""
        assert self._access is not None
        principal = self._access.principal
        require_person(principal)
        self._access.require("read", "tenant", None)
        return principal.tenant_id, principal.subject

    async def _identify(self) -> tuple[str, str]:
        return await anyio.to_thread.run_sync(self._me)

    def _account_view(self, account: AccountRecord, app: AppRecord, is_default: bool) -> dict[str, Any]:
        definition = PROVIDERS.get(account.provider)
        granted = definition.granted_capabilities(account.granted_scopes) if definition else ()
        return {
            "id": account.id, "address": account.address, "status": account.status, "is_default": is_default,
            "capabilities": [c for c in app.capabilities if c in granted],
            "connected_at": account.connected_at.isoformat(),
            "last_used_at": account.last_used_at.isoformat() if account.last_used_at else None,
        }

    def connections(self) -> dict[str, Any]:
        tenant_id, subject = self._me()
        apps = self._store.list_apps(tenant_id)
        if self._store.ring is None:
            return {"items": []}
        found = self._store.connections(tenant_id, subject)
        items = []
        for app in apps:
            mine = [c for c in found if c.app_id == app.id]
            if mine:
                items.append({
                    "app": app.slug, "title": app.title,
                    "accounts": [self._account_view(c.account, app, c.is_default) for c in mine],
                })
        return {"items": items}

    # -- connect ----------------------------------------------------------------------------------------------------

    def _usable_app(self, tenant_id: str, app: AppRecord | None) -> AppRecord:
        if app is None:
            raise _no_app()
        if not app.enabled:
            raise Conflict("this app is turned off", code="app_disabled")
        if app.kind != "oauth":
            raise Conflict("this app does not sign a person in", code="app_kind_unsupported")
        return app

    def _client(self, tenant_id: str, provider: str, http: HttpFactory | None) -> OAuthClient:
        record = self._store.get_client(tenant_id, provider)
        if record is None:
            raise Conflict("an admin has not registered the OAuth client yet", code="oauth_client_missing")
        if record.broken_code is not None:
            raise Conflict("the provider refused the OAuth client; an admin must save it again",
                           code="oauth_client_broken")
        credentials = self._store.client(tenant_id, provider)
        if credentials is None:
            raise Conflict("the OAuth client's secret is missing", code="oauth_client_secret_missing")
        return OAuthClient(PROVIDERS[provider], credentials.client_id, credentials.client_secret, http=http)

    def connect(self, slug: str, payload: Any) -> dict[str, Any]:
        """Start a connect attempt: the provider's sign-in address for this person, good once for ten minutes."""
        tenant_id, subject = self._me()
        body = parse_body(payload, ConnectStart)
        self._accounts.require_key()
        app = self._usable_app(tenant_id, self._store.get_app(tenant_id, slug))
        provider = app.provider or ""
        client = self._client(tenant_id, provider, self._accounts.http)
        callback = redirect_uri()
        if callback is None:
            raise Conflict("EAP_EXTERNAL_BASE_URL is not set: the provider has nowhere to send the person back",
                           code="external_base_url_unset")
        if body.return_to not in return_urls():
            raise InvalidInput("unknown return target", code="return_target_unknown")
        definition = client.definition
        record = self._store.get_client(tenant_id, provider)
        enabled = set(record.capabilities if record else ()) & set(_released(definition))
        capabilities = [c for c in app.capabilities if c in enabled]
        if not capabilities:
            raise Conflict("the OAuth client allows none of this app's capabilities", code="capability_unavailable")
        target = None if body.another_account else self._target(tenant_id, subject, app)
        scopes = list(definition.scopes_for(capabilities))
        if target is not None:
            scopes += [s for s in target.granted_scopes if s not in scopes]
        verifier, challenge = new_pkce()
        state = new_secret()
        flow_id = self._store.create_flow(
            tenant_id, subject, app_id=app.id, provider=provider, state_hash=digest(state), verifier=verifier,
            scopes=scopes, return_to=body.return_to, account_id=target.id if target else None,
            another_account=body.another_account, now=self._accounts.now(), ttl=FLOW_TTL,
        )
        url = client.authorize_url(
            redirect_uri=callback, state=state, challenge=challenge, scopes=scopes,
            login_hint=target.address if target else None, incremental=target is not None,
        )
        return {"flow_id": flow_id, "authorization_url": url}

    def _target(self, tenant_id: str, subject: str, app: AppRecord) -> AccountRecord | None:
        """The account this connect adds to: the app's default, else the person's newest at the provider."""
        mine = self._store.connections(tenant_id, subject, app.id)
        for connection in mine:
            if connection.is_default:
                return connection.account
        accounts = self._store.provider_accounts(tenant_id, subject, app.provider or "")
        return accounts[0] if accounts else None

    async def complete(self, flow_id: str, payload: Any) -> dict[str, Any]:
        """The starter's one attempt, with the ticket that reached their browser: only now is the code exchanged and
        anything connected."""
        tenant_id, subject = await self._identify()
        body = parse_body(payload, ConnectComplete)
        self._accounts.require_key()
        flow, app, client, callback = await anyio.to_thread.run_sync(
            self._claim, tenant_id, subject, flow_id, body.ticket
        )
        try:
            tokens = await client.exchange(flow.code or "", flow.verifier or "", callback, flow.scopes)
            identity = await client.userinfo(tokens.access_token)
        except OAuthError as exc:
            log.warning("connect failed provider=%s call=%s code=%s status=%s", flow.provider, exc.call, exc.code,
                        exc.status)
            if exc.code == "invalid_client":
                await anyio.to_thread.run_sync(self._store.mark_client_broken, tenant_id, flow.provider, exc.code)
                raise Conflict("the provider refused the OAuth client", code="oauth_client_broken") from None
            if exc.code == "provider_unavailable":
                raise Unavailable("the provider did not answer; start again", code="provider_unavailable") from None
            raise Conflict("the provider refused the sign-in; start again", code="provider_refused") from None

        def keep() -> dict[str, Any]:
            if flow.account_id and not flow.another_account:
                expected = self._store.get_account(tenant_id, flow.account_id, subject)
                if expected is not None and expected.provider_account_id != identity.account_id:
                    raise Conflict(
                        "you signed in to another account than the connected one; ask for another account to add it",
                        code="account_mismatch",
                    )
            try:
                account = self._store.save_account(
                    tenant_id, subject, flow.provider, provider_account_id=identity.account_id,
                    address=identity.address, refresh_token=tokens.refresh_token or "", scopes=tokens.scopes,
                    now=self._accounts.now(), app_id=app.id,
                )
            except AccountRevoking:
                raise Conflict(
                    "this account is still being disconnected; try again shortly", code="account_disconnecting"
                ) from None
            except AppGone:
                raise _no_app() from None
            default = any(
                c.is_default and c.account.id == account.id
                for c in self._store.connections(tenant_id, subject, app.id)
            )
            view = self._account_view(account, app, default)
            self._accounts.record.write(
                tenant_id, Actor("user", subject), "connected_account.connect", "connected_account", account.id,
                app=app.slug, provider=flow.provider, capabilities=" ".join(view["capabilities"]),
            )
            return {"app": app.slug, "account": view}

        try:
            if tokens.refresh_token is None:
                raise Conflict("the provider gave no lasting access", code="no_refresh_token")
            return await anyio.to_thread.run_sync(keep)
        except Exception:
            # The exchange made a grant and nothing was kept of it.
            await self._discard(tenant_id, flow.provider, identity.account_id, client,
                                tokens.refresh_token or tokens.access_token)
            raise

    async def _discard(
        self, tenant_id: str, provider: str, provider_account_id: str, client: OAuthClient, token: str
    ) -> None:
        """Ask the provider to end a grant that was not kept. Not when the tenant holds a connection to the same
        provider account: a revocation is account wide and would end that one too. Best effort."""
        if await anyio.to_thread.run_sync(self._store.holds_provider_account, tenant_id, provider, provider_account_id):
            return
        try:
            await client.revoke(token)
        except OAuthError as exc:
            log.warning("an unkept grant could not be revoked provider=%s code=%s status=%s", provider, exc.code,
                        exc.status)

    def _claim(self, tenant_id: str, subject: str, flow_id: str, ticket: str) -> tuple[Any, AppRecord, OAuthClient, str]:
        valid = parse_uuid(flow_id)
        if valid is None or not self._store.flow_exists(tenant_id, subject, valid):
            if valid is not None:
                # The ticket reached somebody who did not start this (a link sent to them): the attempt is over.
                self._store.close_flow(valid, digest(ticket), self._accounts.now())
            raise NotFound("connect attempt not found", code="flow_not_found")
        flow = self._store.claim_completion(tenant_id, subject, valid, self._accounts.now())
        if flow is None:
            raise Conflict("this connect attempt has ended; start again", code="flow_not_open")
        if not hmac.compare_digest(digest(ticket), flow.ticket_hash or ""):
            raise InvalidInput("the ticket does not match; start again", code="flow_ticket_invalid")
        app = self._usable_app(
            tenant_id, next((a for a in self._store.list_apps(tenant_id) if a.id == flow.app_id), None)
        )
        callback = redirect_uri()
        if callback is None:
            raise Conflict("EAP_EXTERNAL_BASE_URL is not set", code="external_base_url_unset")
        return flow, app, self._client(tenant_id, flow.provider, self._accounts.http), callback

    # -- accounts ---------------------------------------------------------------------------------------------------

    def _own_account(self, tenant_id: str, subject: str, account_id: str) -> AccountRecord:
        valid = parse_uuid(account_id)
        found = self._store.get_account(tenant_id, valid, subject) if valid else None
        if found is None:
            raise _no_account()
        return found

    def set_default(self, slug: str, account_id: str) -> None:
        tenant_id, subject = self._me()
        app = self._store.get_app(tenant_id, slug)
        if app is None:
            raise _no_app()
        valid = parse_uuid(account_id)
        if valid is None or not self._store.set_default(tenant_id, subject, app.id, valid):
            raise _no_account()

    async def check(self, account_id: str) -> dict[str, Any]:
        """Take a fresh access token for the account, which is thrown away: does the connection still work?"""
        tenant_id, subject = await self._identify()
        self._accounts.require_key()
        account = await anyio.to_thread.run_sync(self._own_account, tenant_id, subject, account_id)
        error = None
        try:
            await self._accounts.broker.access_token(tenant_id, account.id)
        except AccountUnavailable as exc:
            error = exc.code
        finally:
            self._accounts.broker.forget(tenant_id, account.id)
        now = await anyio.to_thread.run_sync(self._own_account, tenant_id, subject, account.id)
        return {"status": now.status, "error_code": error}

    def _ending(self, tenant_id: str, subject: str, slug: str) -> tuple[list[AccountRecord], list[str]]:
        """The accounts a disconnect of the app would end, and the other apps that end with them."""
        apps = {a.id: a for a in self._store.list_apps(tenant_id)}
        app = next((a for a in apps.values() if a.slug == slug), None)
        if app is None:
            raise _no_app()
        mine = [c.account for c in self._store.connections(tenant_id, subject, app.id)]
        others = {
            apps[other].slug
            for account in mine for other in self._store.apps_of_account(tenant_id, account.id)
            if other != app.id and other in apps
        }
        return mine, sorted(others)

    def disconnect_preview(self, slug: str) -> dict[str, Any]:
        tenant_id, subject = self._me()
        accounts, others = self._ending(tenant_id, subject, slug)
        return {"accounts": len(accounts), "also_ends": others}

    async def disconnect_app(self, slug: str, payload: Any) -> dict[str, Any]:
        """End the app's connection with every account on it. A provider's revocation is account wide, so the other
        apps on those accounts end too, and the caller names them first (`also_ends`)."""
        tenant_id, subject = await self._identify()
        body = parse_body(payload if payload is not None else {}, DisconnectApp)
        self._accounts.require_key()
        accounts, others = await anyio.to_thread.run_sync(self._ending, tenant_id, subject, slug)
        if not set(others) <= set(body.also_ends):
            raise Conflict(
                "other apps use the same sign-in and end with this one; confirm them in also_ends",
                code="disconnect_confirm_required", details=others,
            )
        pending = False
        for account in accounts:
            done = await self._accounts.disconnect(tenant_id, account.id, Actor("user", subject), account.provider)
            pending = pending or not done
        return {"disconnected": bool(accounts), "revocation_pending": pending, "also_ended": others}

    async def disconnect_account(self, account_id: str) -> dict[str, Any]:
        tenant_id, subject = await self._identify()
        self._accounts.require_key()
        account = await anyio.to_thread.run_sync(self._own_account, tenant_id, subject, account_id)
        done = await self._accounts.disconnect(tenant_id, account.id, Actor("user", subject), account.provider)
        return {"disconnected": True, "revocation_pending": not done, "also_ended": []}


# ------------------------------------------------------------------------------------------------- the callback


class ConnectCallbackService:
    """The provider's redirect (design section 2). It takes no platform credential and exchanges nothing: it consumes
    the state once, parks the code sealed, and sends the browser to the return page with a one-time ticket."""

    def __init__(self, store: ConnectedAccountStore, clock: Any = None) -> None:
        self._store = store
        self._clock = clock

    def receive(self, state: str | None, code: str | None, error: str | None) -> str | None:
        """Where to send the browser, or None for every request that is no live attempt."""
        if not state or len(state) > 200 or self._store.ring is None:
            return None
        refused = bool(error) or not code or len(code) > 4096
        ticket = None if refused else new_secret()
        flow = self._store.receive_callback(
            digest(state), self._clock.now() if self._clock else _now(),
            code=None if refused else code, ticket_hash=None if ticket is None else digest(ticket),
        )
        if flow is None:
            return None
        target = return_urls().get(flow.return_to)
        if target is None:
            return None
        parts = urlsplit(target)
        if ticket is None:
            query = urlencode([*parse_qsl(parts.query, keep_blank_values=True), ("status", "failed")])
            return urlunsplit(parts._replace(query=query))
        return urlunsplit(parts._replace(fragment=urlencode({"flow": flow.id, "ticket": ticket})))


# ------------------------------------------------------------------------------------------------- maintenance


class AccountMaintenance:
    """What nobody asks for: retry revocations, drop old flows, disconnect people who left."""

    def __init__(
        self, accounts: Accounts, membership: MembershipSource | None, account_prefixes: Sequence[str] = ()
    ) -> None:
        self._account_prefixes = tuple(account_prefixes)
        self._accounts = accounts
        self._store = accounts.store
        self._membership = membership if membership is not None and getattr(membership, "configured", True) else None

    async def retry_revocations(self) -> None:
        if self._store.ring is not None:
            await self._accounts.broker.retry_revocations()

    async def prune_flows(self) -> None:
        await anyio.to_thread.run_sync(self._store.prune_flows, self._accounts.now() - FLOW_KEEP)

    async def member_removed(self, tenant_id: str, member_id: str) -> None:
        """A member was removed through the platform: their accounts end at once."""
        if self._store.ring is not None:
            # The removal was made in this source: only its own subjects end.
            source = getattr(self._membership, "name", None)  # a source's subjects are `<its name>:<id>`
            subjects = member_subjects(member_id, (f"{source}:",) if source else self._account_prefixes)
            await disconnect_subjects(self._accounts, tenant_id, subjects, PLATFORM, "member_removed")

    async def sweep_memberships(self) -> None:
        """For changes made in the identity provider: disconnect after a day of a definite "not a member". Only the
        source's own subjects (`<source>:<id>`) are asked about: for anybody else's, "no roles" says nothing. A source
        that cannot answer changes nothing."""
        if self._membership is None or self._store.ring is None:
            return
        own = f"{self._membership.name}:"
        for tenant_id, subject, since in await anyio.to_thread.run_sync(self._store.holders):
            if not subject.startswith(own):
                continue
            try:
                roles = await self._membership.roles_of(tenant_id, subject)
            except Exception as exc:  # noqa: BLE001 - cannot tell: leave the person alone
                log_failure(log, "membership could not be checked", exc, code="membership_unknown")
                continue
            now = self._accounts.now()
            if roles:
                if since is not None:
                    await anyio.to_thread.run_sync(self._store.set_not_member, tenant_id, subject, None)
            elif since is None:
                await anyio.to_thread.run_sync(self._store.set_not_member, tenant_id, subject, now)
            elif now - since >= NOT_MEMBER_GRACE:
                await disconnect_subjects(self._accounts, tenant_id, (subject,), PLATFORM, "not_a_member")
