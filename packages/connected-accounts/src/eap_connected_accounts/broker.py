"""Access tokens at use time, and disconnect (design 4.2 and 7).

An access token lives in this process's memory only, keyed by the account and its token version. Refresh takes a
lease on the account row, so no two processes refresh one account at the same time; the provider is called outside any
transaction, and the answer is written only while the account is unchanged. A rotated refresh token is stored before
its access token is used."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from eap_connected_accounts.definitions import provider as shipped
from eap_connected_accounts.oauth import HttpFactory, OAuthClient, OAuthError
from eap_connected_accounts.store import AccountSnapshot, AccountStore

log = logging.getLogger("eap_connected_accounts.broker")

LEASE = timedelta(seconds=30)  # longer than a provider call may take (oauth.TIMEOUT_SECONDS)
EXPIRY_MARGIN = timedelta(seconds=60)
LEASE_WAIT_SECONDS = 35.0
POLL_SECONDS = 0.1
REVOCATION_RETRY = timedelta(hours=24)

Event = Callable[[str, str, str, str], None]  # (event, tenant_id, account_id, provider)


class AccountUnavailable(Exception):
    """No token. `code`: `account_not_found`, `account_needs_reauth`, `account_disconnected`, `oauth_client_missing`,
    `oauth_client_broken`, `provider_unavailable`, `account_refresh_busy`. `retryable`: the same call may succeed
    later with nobody doing anything."""

    def __init__(self, code: str, *, retryable: bool = False) -> None:
        self.code = code
        self.retryable = retryable
        super().__init__(code)


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


@dataclass(frozen=True)
class _Cached:
    token: str = field(repr=False)
    version: int
    expires_at: datetime


class TokenBroker:
    def __init__(
        self, store: AccountStore, *, http: HttpFactory | None = None, clock: Any = None, on_event: Event | None = None
    ) -> None:
        self._store = store
        self._http = http
        self._clock = clock or SystemClock()
        self._on_event = on_event
        self._cache: dict[tuple[str, str], _Cached] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    def _oauth(self, provider_id: str, client_id: str, client_secret: str) -> OAuthClient:
        definition = shipped(provider_id)
        if definition is None:
            raise AccountUnavailable("oauth_client_missing")
        return OAuthClient(definition, client_id, client_secret, http=self._http)

    async def _tell(self, event: str, tenant_id: str, account_id: str, provider_id: str) -> None:
        if self._on_event is not None:
            await asyncio.to_thread(self._on_event, event, tenant_id, account_id, provider_id)

    def forget(self, tenant_id: str, account_id: str) -> None:
        """Drop the cached token (a provider refused it, or the caller wants a fresh one)."""
        self._cache.pop((tenant_id, account_id), None)

    async def access_token(self, tenant_id: str, account_id: str) -> str:
        key = (tenant_id, account_id)
        async with self._locks.setdefault(key, asyncio.Lock()):
            deadline = time.monotonic() + LEASE_WAIT_SECONDS
            while True:
                account = await asyncio.to_thread(self._store.snapshot, tenant_id, account_id)
                if account is None:
                    raise AccountUnavailable("account_not_found")
                if account.status != "active" or account.refresh_token is None:
                    self.forget(tenant_id, account_id)
                    raise AccountUnavailable(
                        "account_needs_reauth" if account.status == "needs_reauth" else "account_disconnected"
                    )
                cached = self._cache.get(key)
                now = self._clock.now()
                if cached and cached.version == account.token_version and cached.expires_at - now > EXPIRY_MARGIN:
                    return cached.token
                lease = now + LEASE
                claimed = await asyncio.to_thread(
                    self._store.claim_refresh, tenant_id, account_id, account.token_version, lease, now
                )
                if not claimed:
                    if time.monotonic() > deadline:
                        raise AccountUnavailable("account_refresh_busy", retryable=True)
                    await asyncio.sleep(POLL_SECONDS)
                    continue
                try:
                    token = await self._refresh(account, lease)
                finally:
                    await asyncio.to_thread(self._store.release_refresh, tenant_id, account_id, lease)
                if token is not None:
                    return token

    async def _refresh(self, account: AccountSnapshot, lease: datetime) -> str | None:
        """One refresh under the lease. None: the account or the lease changed meanwhile, read it again."""
        tenant_id, account_id = account.tenant_id, account.id
        client = await asyncio.to_thread(self._store.client, tenant_id, account.provider)
        if client is None:
            raise AccountUnavailable("oauth_client_missing")
        oauth = self._oauth(account.provider, client.client_id, client.client_secret)
        try:
            tokens = await oauth.refresh(account.refresh_token or "")
        except OAuthError as exc:
            if exc.code == "invalid_grant":
                marked = await asyncio.to_thread(
                    self._store.mark_needs_reauth, tenant_id, account_id, account.token_version, "invalid_grant", lease
                )
                if not marked:  # a reconnect or a rotation got there first
                    return None
                self.forget(tenant_id, account_id)
                await self._tell("needs_reauth", tenant_id, account_id, account.provider)
                raise AccountUnavailable("account_needs_reauth") from None
            if exc.code == "invalid_client":
                await asyncio.to_thread(self._store.mark_client_broken, tenant_id, account.provider, exc.code)
                raise AccountUnavailable("oauth_client_broken") from None
            log.warning("token refresh failed provider=%s code=%s status=%s", account.provider, exc.code, exc.status)
            raise AccountUnavailable("provider_unavailable", retryable=True) from None
        now = self._clock.now()
        rotated = tokens.refresh_token if tokens.refresh_token != account.refresh_token else None
        version = await asyncio.to_thread(
            self._store.record_refresh, tenant_id, account_id, account.token_version, rotated, now, lease
        )
        if version is None:
            return None
        self._cache[(tenant_id, account_id)] = _Cached(
            tokens.access_token, version, now + timedelta(seconds=tokens.expires_in)
        )
        return tokens.access_token

    # -- disconnect --------------------------------------------------------------------------------------------------

    async def disconnect(self, tenant_id: str, account_id: str) -> bool:
        """Make the account unusable at once, ask the provider to end the grant, delete the credential. False when the
        provider could not be asked: the credential is kept for the retries (`retry_revocations`)."""
        self.forget(tenant_id, account_id)
        if not await asyncio.to_thread(self._store.begin_revoke, tenant_id, account_id, self._clock.now()):
            return True
        return await self._revoke(tenant_id, account_id)

    async def _revoke(self, tenant_id: str, account_id: str) -> bool:
        account = await asyncio.to_thread(self._store.snapshot, tenant_id, account_id)
        if account is None or account.status != "revoking":
            return True
        definition = shipped(account.provider)
        if account.refresh_token is not None and definition is not None:
            try:
                # Revocation takes the token alone: it works without (or after a change of) the OAuth client.
                await OAuthClient(definition, "", "", http=self._http).revoke(account.refresh_token)
            except OAuthError as exc:
                log.warning("revocation failed provider=%s code=%s status=%s", account.provider, exc.code, exc.status)
                return False
        await asyncio.to_thread(self._store.finish_revoke, tenant_id, account_id, self._clock.now())
        return True

    async def retry_revocations(self) -> None:
        """Every account still `revoking`: ask again, and after a day delete the credential anyway."""
        for tenant_id, account_id, asked_at in await asyncio.to_thread(self._store.pending_revocations):
            if await self._revoke(tenant_id, account_id):
                continue
            if self._clock.now() - asked_at < REVOCATION_RETRY:
                continue
            account = await asyncio.to_thread(self._store.snapshot, tenant_id, account_id)
            await asyncio.to_thread(self._store.finish_revoke, tenant_id, account_id, self._clock.now())
            if account is not None:
                await self._tell("revocation_abandoned", tenant_id, account_id, account.provider)
