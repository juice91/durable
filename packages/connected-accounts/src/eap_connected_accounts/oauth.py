"""The authorization-code client with PKCE. Every request goes through the outbound policy restricted to the
provider definition's hosts. A failure is a stable code: no URL, token, code or response body is kept in it."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx2

from eap_secrets.outbound import OutboundPolicy

from eap_connected_accounts.definitions import ProviderDefinition

TIMEOUT_SECONDS = 10.0
DEFAULT_EXPIRES_IN = 300
HttpFactory = Callable[[], httpx2.AsyncClient]
_REFUSALS = frozenset({"invalid_grant", "invalid_client"})
_CODE = re.compile(r"[a-z_]{1,40}")


class OAuthError(Exception):
    """`code` is `invalid_grant`, `invalid_client`, `provider_refused`, `provider_unavailable`, `response_invalid`
    or `other` (the token endpoint's `error` field was not a string); `status` is the HTTP status when there was one.
    A code that is not a short `a-z_` word is kept as `other`, so it is safe to log."""

    def __init__(self, code: str, call: str, status: int | None = None) -> None:
        self.code = code if _CODE.fullmatch(code) else "other"
        self.call = call
        self.status = status
        super().__init__(self.code, call, status)

    def __str__(self) -> str:
        return f"{self.call}: {self.code}" + (f" (HTTP {self.status})" if self.status else "")


@dataclass(frozen=True)
class TokenSet:
    access_token: str = field(repr=False)
    expires_in: int
    scopes: tuple[str, ...]
    refresh_token: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Identity:
    """The account at the provider. Both are personal data."""

    account_id: str = field(repr=False)
    address: str | None = field(default=None, repr=False)


def new_secret() -> str:
    """256 random bits, URL safe: a state, a ticket."""
    return secrets.token_urlsafe(32)


def digest(value: str) -> str:
    """What is stored of a state or a ticket."""
    return hashlib.sha256(value.encode()).hexdigest()


def new_pkce() -> tuple[str, str]:
    """(verifier, S256 challenge)."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class OAuthClient:
    def __init__(
        self, definition: ProviderDefinition, client_id: str, client_secret: str, *, http: HttpFactory | None = None
    ) -> None:
        self.definition = definition
        self._client_id = client_id
        self._client_secret = client_secret
        self._factory = http

    def _http(self) -> httpx2.AsyncClient:
        if self._factory is not None:
            return self._factory()
        policy = OutboundPolicy(only_hosts=self.definition.api_hosts)
        return policy.http_client(timeout=TIMEOUT_SECONDS)

    def authorize_url(
        self, *, redirect_uri: str, state: str, challenge: str, scopes: Sequence[str], login_hint: str | None,
        incremental: bool,
    ) -> str:
        definition = self.definition
        query = {
            "client_id": self._client_id, "redirect_uri": redirect_uri, "response_type": "code",
            "scope": " ".join(scopes), "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
            **definition.authorize_params,
        }
        if incremental and definition.incremental_param is not None:
            name, value = definition.incremental_param
            query[name] = value
        if login_hint:
            query["login_hint"] = login_hint
        return f"{definition.authorize_url}?{urlencode(query)}"

    async def _send(self, call: str, method: str, url: str, **kwargs: Any) -> httpx2.Response:
        try:
            async with self._http() as http:
                return await http.request(method, url, **kwargs)
        except Exception:  # noqa: BLE001 - a transport or policy failure: its text may carry the URL
            raise OAuthError("provider_unavailable", call) from None

    @staticmethod
    def _json(call: str, response: httpx2.Response) -> dict[str, Any]:
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            code = "provider_unavailable" if response.status_code >= 500 or response.status_code == 200 else "provider_refused"
            raise OAuthError(code, call, response.status_code)
        return body

    async def _token(self, call: str, form: dict[str, str], asked: Sequence[str] = ()) -> TokenSet:
        form = {**form, "client_id": self._client_id, "client_secret": self._client_secret}
        response = await self._send(call, "POST", self.definition.token_url, data=form)
        if response.status_code >= 500 or response.status_code == 429:
            raise OAuthError("provider_unavailable", call, response.status_code)
        body = self._json(call, response)
        if response.status_code != 200:
            error = body.get("error")
            if error is not None and not isinstance(error, str):
                raise OAuthError("other", call, response.status_code)
            raise OAuthError(error if error in _REFUSALS else "provider_refused", call, response.status_code)
        access, refresh, scope = body.get("access_token"), body.get("refresh_token"), body.get("scope")
        if not isinstance(access, str) or not access:
            raise OAuthError("response_invalid", call, response.status_code)
        try:
            expires_in = int(body.get("expires_in") or DEFAULT_EXPIRES_IN)
        except (TypeError, ValueError):
            raise OAuthError("response_invalid", call, response.status_code) from None
        return TokenSet(
            access_token=access,
            expires_in=expires_in,
            scopes=tuple(scope.split()) if isinstance(scope, str) else tuple(asked),
            refresh_token=refresh if isinstance(refresh, str) and refresh else None,
        )

    async def exchange(self, code: str, verifier: str, redirect_uri: str, scopes: Sequence[str] = ()) -> TokenSet:
        """`scopes` is what was asked, used when the answer names none."""
        form = {"grant_type": "authorization_code", "code": code, "code_verifier": verifier, "redirect_uri": redirect_uri}
        return await self._token("token exchange", form, scopes)

    async def refresh(self, refresh_token: str) -> TokenSet:
        return await self._token("token refresh", {"grant_type": "refresh_token", "refresh_token": refresh_token})

    async def userinfo(self, access_token: str) -> Identity:
        response = await self._send(
            "userinfo", "GET", self.definition.userinfo_url, headers={"Authorization": f"Bearer {access_token}"}
        )
        if response.status_code != 200:
            code = "provider_unavailable" if response.status_code >= 500 else "provider_refused"
            raise OAuthError(code, "userinfo", response.status_code)
        body = self._json("userinfo", response)
        account_id, address = body.get("sub"), body.get("email")
        if not isinstance(account_id, str) or not account_id:
            raise OAuthError("response_invalid", "userinfo", response.status_code)
        return Identity(account_id=account_id, address=address if isinstance(address, str) else None)

    async def revoke(self, token: str) -> None:
        """End the grant behind `token`. A token the provider no longer knows is already ended."""
        response = await self._send("revoke", "POST", self.definition.revoke_url, data={"token": token})
        if response.status_code == 200:
            return
        if response.status_code == 400 and self._json("revoke", response).get("error") == "invalid_token":
            return
        raise OAuthError("provider_unavailable", "revoke", response.status_code)
