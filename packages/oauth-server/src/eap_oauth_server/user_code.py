"""The short code a person types into Studio to approve a connection."""

from __future__ import annotations

import hashlib
import secrets

# No 0 O 1 I L: nothing a person can misread.
ALPHABET = "ABCDEFGHJKMNPQRSTVWXYZ23456789"
LENGTH = 8


def new_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(LENGTH))


def display(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"


def normalise(entered: str) -> str | None:
    """Upper-case, drop dashes and spaces; None unless exactly eight characters of the alphabet."""
    code = entered.upper().replace("-", "").replace(" ", "")
    if len(code) != LENGTH or not set(code) <= set(ALPHABET):
        return None
    return code


def hash_of(code: str) -> str:
    """SHA-256 hex of the normalised code. The person types only the code, so the hash cannot include the request id."""
    return hashlib.sha256(code.encode("ascii")).hexdigest()
