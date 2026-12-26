"""The auth modes: which credentials each one takes and how it attaches them to a request.

``MODES`` is the only list of mode names. Nothing here logs, and no error carries an input: a credential must not
reach a message, a ``repr`` or a traceback.
"""

from __future__ import annotations

import base64
import re
import unicodedata
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Literal
from urllib.parse import quote, quote_plus

from pydantic import BaseModel, ConfigDict, Field, model_validator

STEP_MODES = ("none", "api_token", "basic")
MODES = (*STEP_MODES, "oauth2_client_credentials")

_MESSAGES = {
    "auth_conflict": "the request sets a header or query parameter that the connection writes",
    "connection_host_refused": "the connection does not allow this address",
    "connection_mode_unsupported": "a step cannot use this connection's auth mode",
    "connection_target_invalid": "what to call is missing or contradictory",
    "secret_not_found": "a secret of the connection is missing",
    "secret_unreadable": "a secret of the connection cannot be sent",
}


class ConnectionConfigError(ValueError):
    """A refusal: a stable ``code`` and fixed text. Never built from an input."""

    def __init__(self, code: str) -> None:
        super().__init__(_MESSAGES[code])
        self.code = code

    def __reduce__(self) -> tuple[type[ConnectionConfigError], tuple[str]]:
        return type(self), (self.code,)  # the default would rebuild it from the message


_CONFIG = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, populate_by_name=True)
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
# The HTTP client owns these: a credential written there would change where or how the request is read.
_RESERVED_HEADERS = frozenset({"host", "content-length", "connection", "transfer-encoding"})


def _has_control(text: str) -> bool:
    # Cs (a lone surrogate) cannot be encoded, and the encoder's error would quote the text.
    return any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in text)


def _header_safe(text: str) -> bool:
    return all(" " <= c <= "~" for c in text)


class ApiTokenAuth(BaseModel):
    model_config = _CONFIG

    mode: Literal["api_token"]
    place: Literal["header", "query"] = Field(default="header", alias="in")
    name: str = "Authorization"
    # None: "Bearer " for the Authorization header, nothing for any other header and for a query parameter.
    prefix: str | None = None

    @model_validator(mode="after")
    def _sendable(self) -> ApiTokenAuth:
        if self.place == "header":
            if not _HEADER_NAME.fullmatch(self.name) or self.name.lower() in _RESERVED_HEADERS:
                raise ValueError("not a header name a connection may write")
            if not _header_safe(self.prefix or ""):
                raise ValueError("the prefix cannot be sent in a header")
        elif not self.name or _has_control(self.name) or _has_control(self.prefix or ""):
            raise ValueError("not a query parameter name or prefix")
        return self


class BasicAuth(BaseModel):
    model_config = _CONFIG

    mode: Literal["basic"]
    username: str | None = None

    @model_validator(mode="after")
    def _sendable(self) -> BasicAuth:
        if ":" in (self.username or "") or _has_control(self.username or ""):
            raise ValueError("not a Basic user name")
        return self


class NoAuth(BaseModel):
    model_config = _CONFIG

    mode: Literal["none"]


Auth = Annotated[NoAuth | ApiTokenAuth | BasicAuth, Field(discriminator="mode")]


@dataclass(frozen=True)
class Attached:
    """What a mode adds to a request. ``mask`` holds every form of the credential an answer could repeat."""

    # repr=False: each of these holds the credential.
    headers: dict[str, str] = field(repr=False)
    query: tuple[tuple[str, str], ...] = field(repr=False)
    mask: tuple[str, ...] = field(repr=False)


_CREDENTIAL_KEYS: dict[str, tuple[str, ...]] = {"none": (), "api_token": ("token",), "basic": ("password",)}


def credential_keys(mode: str) -> tuple[str, ...]:
    if mode not in _CREDENTIAL_KEYS:
        raise ConnectionConfigError("connection_mode_unsupported")
    return _CREDENTIAL_KEYS[mode]


def _clean(value: str) -> str:
    """The value without the newline a paste leaves behind; anything else that cannot be sent is refused."""
    value = value.rstrip("\r\n")
    if not value or _has_control(value):
        raise ConnectionConfigError("secret_unreadable")
    return value


def attach(auth: Auth, credentials: Mapping[str, str], optional: Collection[str] = ()) -> Attached:
    """``optional`` covers absence only: a credential that is there but broken never becomes an anonymous call."""
    nothing = Attached(headers={}, query=(), mask=())
    keys = credential_keys(auth.mode)
    if not keys:
        return nothing
    (key,) = keys
    if key not in credentials:
        if key in optional:
            return nothing
        raise ConnectionConfigError("secret_not_found")
    value = _clean(credentials[key])

    if isinstance(auth, BasicAuth):
        encoded = base64.b64encode(f"{auth.username or ''}:{value}".encode()).decode("ascii")
        return Attached(headers={"Authorization": f"Basic {encoded}"}, query=(), mask=(value, encoded))

    assert isinstance(auth, ApiTokenAuth)
    prefix = auth.prefix
    if prefix is None:
        prefix = "Bearer " if auth.place == "header" and auth.name.lower() == "authorization" else ""
    sent = prefix + value
    if auth.place == "query":
        mask = dict.fromkeys((value, quote(value, safe=""), quote_plus(value)))
        return Attached(headers={}, query=((auth.name, sent),), mask=tuple(mask))
    # The HTTP client refuses these with an error that quotes the whole value.
    if not _header_safe(sent) or sent != sent.strip():
        raise ConnectionConfigError("secret_unreadable")
    return Attached(headers={auth.name: sent}, query=(), mask=(value,))


def check_conflict(attached: Attached, headers: Iterable[str], query: Iterable[str]) -> None:
    """Refuse a request that sets what the mode writes. Names compare without case, the safe side for both."""
    for written, given in ((attached.headers, headers), ((name for name, _ in attached.query), query)):
        if {name.casefold() for name in written} & {name.strip().casefold() for name in given}:
            raise ConnectionConfigError("auth_conflict")
