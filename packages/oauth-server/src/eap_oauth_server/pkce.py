"""PKCE, S256 only (RFC 7636)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re

_VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43}$")


def looks_like_challenge(challenge: str) -> bool:
    """An S256 challenge is the unpadded base64url of a SHA-256 digest: exactly 43 characters."""
    return bool(_CHALLENGE.match(challenge))


def challenge_for(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def verify_s256(verifier: str, challenge: str) -> bool:
    """RFC 7636 section 4.6: BASE64URL(SHA256(verifier)) == challenge, verifier 43..128 unreserved characters."""
    if not _VERIFIER.match(verifier):
        return False
    return hmac.compare_digest(challenge_for(verifier), challenge)
