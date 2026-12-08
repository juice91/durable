"""Opaque token shapes. Only the SHA-256 hex of a secret is ever stored."""

from __future__ import annotations

import hashlib
import re
import secrets

ACCESS_PREFIX = "eat_"
REFRESH_PREFIX = "ert_"
_BODY = r"[A-Za-z0-9_-]{43}"
_ACCESS = re.compile(rf"^{ACCESS_PREFIX}{_BODY}$")
_REFRESH = re.compile(rf"^{REFRESH_PREFIX}{_BODY}$")


def new_secret() -> str:
    """43 base64url characters (256 bits)."""
    return secrets.token_urlsafe(32)


def new_access_token() -> str:
    return ACCESS_PREFIX + new_secret()


def new_refresh_token() -> str:
    return REFRESH_PREFIX + new_secret()


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def looks_like_access_token(credential: str) -> bool:
    return bool(_ACCESS.match(credential))


def looks_like_refresh_token(credential: str) -> bool:
    return bool(_REFRESH.match(credential))
