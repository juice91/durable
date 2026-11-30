"""A fake provider and an in-memory account store, for tests of this package and of the platform. No network."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2

from eap_connected_accounts.definitions import provider
from eap_connected_accounts.store import AccountSnapshot, ClientCredentials


class ManualClock:
    def __init__(self) -> None:
        self._offset = timedelta()

    def now(self) -> datetime:
        return datetime.now(timezone.utc) + self._offset

    def advance(self, by: timedelta) -> None:
        self._offset += by


@dataclass(frozen=True)
class _Grant:
    sub: str
    email: str
    scopes: tuple[str, ...]


class FakeProvider:
    """Answers the token, revoke and userinfo endpoints of a shipped definition (Google by default) as a transport,
    and plays the person at the consent page (`consent`). `fail`: `server_error`, `timeout` or `not_json`."""

    def __init__(
        self, client_id: str = "client-1", client_secret: str = "secret-1", *, rotate: bool = False,
        provider_id: str = "google",
    ) -> None:
        definition = provider(provider_id)
        assert definition is not None
        self.definition = definition
        self.client_id = client_id
        self.client_secret = client_secret
        self.rotate = rotate
        self.expires_in = 3600
        self.delay = 0.0
        self.fail: str | None = None
        self.no_refresh_token = False  # an exchange that answers an access token alone
        self.refreshes = 0
        self.exchanges = 0
        self.rejected_refreshes = 0
        self.overlapping_refreshes = 0
        self.refresh_started = asyncio.Event()
        self.issued: list[str] = []  # every token and code handed out, for leak checks
        self._in_flight = 0
        self._codes: dict[str, tuple[str, str, _Grant]] = {}
        self._refresh: dict[str, _Grant] = {}
        self._access: dict[str, _Grant] = {}
        self._revoked: set[str] = set()

    def http_client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle))

    def _new(self, prefix: str) -> str:
        value = f"fake-{prefix}-{secrets.token_urlsafe(24)}"
        self.issued.append(value)
        return value

    def consent(
        self, authorize_url: str, *, sub: str = "acct-1", email: str = "person@example.test",
        granted: Sequence[str] | None = None,
    ) -> str:
        """The person agrees at the authorize URL (to `granted`, default everything asked): the code."""
        query = {k: v[0] for k, v in parse_qs(urlsplit(authorize_url).query).items()}
        assert query["client_id"] == self.client_id and query["code_challenge_method"] == "S256"
        scopes = tuple(granted if granted is not None else query["scope"].split())
        code = self._new("code")
        self._codes[code] = (query["code_challenge"], query["redirect_uri"], _Grant(sub, email, scopes))
        return code

    def issue(self, *, sub: str = "acct-1", email: str = "person@example.test", scopes: Sequence[str] = ()) -> str:
        """A refresh token as an earlier consent would have left."""
        token = self._new("refresh")
        self._refresh[token] = _Grant(sub, email, tuple(scopes))
        return token

    def revoke(self, token: str) -> None:
        self._refresh.pop(token, None)
        self._revoked.add(token)

    def revoke_all(self) -> None:
        for token in list(self._refresh):
            self.revoke(token)

    def revoked(self, token: str) -> bool:
        return token in self._revoked

    async def _handle(self, request: httpx2.Request) -> httpx2.Response:
        if self.fail == "timeout":
            raise httpx2.ReadTimeout("boom-body")
        if self.fail == "server_error":
            return httpx2.Response(503, text="boom-body")
        if self.fail == "not_json":
            return httpx2.Response(200, text="boom-body")
        url = str(request.url).split("?")[0]
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if url == self.definition.userinfo_url:
            grant = self._access.get(request.headers.get("authorization", "").removeprefix("Bearer "))
            if grant is None:
                return httpx2.Response(401, json={"error": "invalid_token"})
            return httpx2.Response(200, json={"sub": grant.sub, "email": grant.email})
        if url == self.definition.revoke_url:
            token = form.get("token", "")
            if token in self._access:  # revoking an access token ends the grant it came from
                self._revoked.add(token)
                return httpx2.Response(200, json={})
            if token not in self._refresh:
                return httpx2.Response(400, json={"error": "invalid_token"})
            self.revoke(token)
            return httpx2.Response(200, json={})
        assert url == self.definition.token_url, "the fake was asked for an endpoint it does not have"
        if (form.get("client_id"), form.get("client_secret")) != (self.client_id, self.client_secret):
            return httpx2.Response(401, json={"error": "invalid_client"})
        if form.get("grant_type") == "authorization_code":
            return self._exchange(form)
        return await self._refreshed(form)

    def _tokens(self, grant: _Grant, refresh: str | None) -> httpx2.Response:
        access = self._new("access")
        self._access[access] = grant
        body: dict[str, Any] = {"access_token": access, "expires_in": self.expires_in, "scope": " ".join(grant.scopes)}
        if refresh is not None:
            body["refresh_token"] = refresh
        return httpx2.Response(200, json=body)

    def _exchange(self, form: dict[str, str]) -> httpx2.Response:
        found = self._codes.pop(form.get("code", ""), None)
        if found is None:
            return httpx2.Response(400, json={"error": "invalid_grant"})
        challenge, redirect_uri, grant = found
        verifier = form.get("code_verifier", "")
        offered = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if offered != challenge or form.get("redirect_uri") != redirect_uri:
            return httpx2.Response(400, json={"error": "invalid_grant"})
        self.exchanges += 1
        if self.no_refresh_token:
            return self._tokens(grant, None)
        refresh = self._new("refresh")
        self._refresh[refresh] = grant
        return self._tokens(grant, refresh)

    async def _refreshed(self, form: dict[str, str]) -> httpx2.Response:
        token = form.get("refresh_token", "")
        self.overlapping_refreshes += 1 if self._in_flight else 0
        self._in_flight += 1
        self.refresh_started.set()
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            grant = self._refresh.get(token)
            if grant is None:
                self.rejected_refreshes += 1
                return httpx2.Response(400, json={"error": "invalid_grant"})
            self.refreshes += 1
            rotated = None
            if self.rotate:
                self.revoke(token)
                rotated = self._new("refresh")
                self._refresh[rotated] = grant
            return self._tokens(grant, rotated)
        finally:
            self._in_flight -= 1


@dataclass
class _Row:
    snapshot: AccountSnapshot
    lease: datetime | None = None
    asked: datetime | None = None


class MemoryAccountStore:
    """The broker's storage protocol in memory. `before_write` / `after_write` run around a refresh's write."""

    def __init__(self, client_id: str = "client-1", client_secret: str = "secret-1") -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.broken_clients: dict[tuple[str, str], str] = {}
        self.before_write: Any = None
        self.after_write: Any = None
        self._rows: dict[tuple[str, str], _Row] = {}

    def add_account(self, tenant_id: str, provider_id: str, refresh_token: str, scopes: Sequence[str]) -> str:
        account_id = str(uuid.uuid4())
        snapshot = AccountSnapshot(tenant_id, account_id, provider_id, "active", 1, refresh_token)
        self._rows[(tenant_id, account_id)] = _Row(snapshot)
        return account_id

    def status(self, tenant_id: str, account_id: str) -> str:
        return self._rows[(tenant_id, account_id)].snapshot.status

    def refresh_token(self, tenant_id: str, account_id: str) -> str | None:
        return self._rows[(tenant_id, account_id)].snapshot.refresh_token

    def take_lease(self, tenant_id: str, account_id: str) -> datetime:
        """Another process claims the lease, as after it expired."""
        row = self._rows[(tenant_id, account_id)]
        row.lease = datetime(2000, 1, 1, tzinfo=timezone.utc)  # taken, and long expired again
        return row.lease

    def reconnect(self, tenant_id: str, account_id: str, refresh_token: str) -> None:
        self._set(tenant_id, account_id, status="active", refresh_token=refresh_token, bump=True)

    def _set(self, tenant_id: str, account_id: str, bump: bool = False, **changes: Any) -> None:
        row = self._rows[(tenant_id, account_id)]
        if bump:
            changes["token_version"] = row.snapshot.token_version + 1
        row.snapshot = replace(row.snapshot, **changes)

    def _at(self, tenant_id: str, account_id: str, version: int) -> _Row | None:
        row = self._rows.get((tenant_id, account_id))
        ok = row is not None and row.snapshot.status == "active" and row.snapshot.token_version == version
        return row if ok else None

    def snapshot(self, tenant_id: str, account_id: str) -> AccountSnapshot | None:
        row = self._rows.get((tenant_id, account_id))
        return None if row is None else row.snapshot

    def client(self, tenant_id: str, provider_id: str) -> ClientCredentials | None:
        return ClientCredentials(self.client_id, self.client_secret)

    def claim_refresh(self, tenant_id, account_id, version, lease_until, now) -> bool:
        row = self._at(tenant_id, account_id, version)
        if row is None or (row.lease is not None and row.lease > now):
            return False
        row.lease = lease_until
        return True

    def release_refresh(self, tenant_id, account_id, lease_until) -> None:
        row = self._rows.get((tenant_id, account_id))
        if row is not None and row.lease == lease_until:
            row.lease = None

    def record_refresh(self, tenant_id, account_id, version, rotated, now, lease_until) -> int | None:
        if self.before_write:
            self.before_write()
        row = self._at(tenant_id, account_id, version)
        if row is None or row.lease != lease_until:
            return None
        if rotated is not None:
            self._set(tenant_id, account_id, bump=True, refresh_token=rotated)
        if self.after_write:
            self.after_write()
        return row.snapshot.token_version

    def mark_needs_reauth(self, tenant_id, account_id, version, reason, lease_until) -> bool:
        row = self._at(tenant_id, account_id, version)
        if row is None or row.lease != lease_until:
            return False
        self._set(tenant_id, account_id, status="needs_reauth")
        return True

    def mark_client_broken(self, tenant_id, provider_id, reason) -> None:
        self.broken_clients[(tenant_id, provider_id)] = reason

    def begin_revoke(self, tenant_id, account_id, now) -> bool:
        row = self._rows.get((tenant_id, account_id))
        if row is None or row.snapshot.status == "revoked":
            return False
        row.asked = row.asked or now
        self._set(tenant_id, account_id, bump=True, status="revoking")
        return True

    def finish_revoke(self, tenant_id, account_id, now) -> None:
        self._set(tenant_id, account_id, status="revoked", refresh_token=None)

    def pending_revocations(self) -> list[tuple[str, str, datetime]]:
        return [(t, a, row.asked) for (t, a), row in self._rows.items() if row.snapshot.status == "revoking" and row.asked]
