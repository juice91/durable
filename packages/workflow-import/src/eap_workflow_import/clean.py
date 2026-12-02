"""Everything copied from a file passes here: literal secrets, secret references and e-mail addresses are removed,
markers and placeholders become data, and identifiers are shown only when they look like identifiers."""

from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

SECRET_PATTERN = re.compile(
    r"sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{16,}|"
    r"AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16}|\b\d{8,10}:AA[A-Za-z0-9_-]{30,}|app-[A-Za-z0-9]{20,}|"
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|"
    r"(?<=Bearer )[A-Za-z0-9._~+/=-]{20,}|(?<=Basic )[A-Za-z0-9+/=]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
# Any mention of a stored secret: a file must not name one of the tenant's secrets.
SECRET_REFERENCE = re.compile(r"secret:[A-Za-z0-9_.{}-]*", re.IGNORECASE)
EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@(?!example\.com\b)[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
# What a stored text must not carry: control characters other than tab, line feed and carriage return
# (0x09, 0x0a, 0x0d), and lone surrogates. A table of code points, not a regex range.
_UNSTORABLE = dict.fromkeys((*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20), *range(0xD800, 0xE000)))
_HOST = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
_IDENTIFIER = re.compile(r"^[A-Za-z0-9._:/-]{1,64}$")
_SENSITIVE_NAMES = ("authorization", "apikey", "token", "secret", "password", "passwd", "cookie", "credential",
                    "privatekey", "accesskey")
MAX_TEXT = 8000
# How far past a limit text is still read, so that a secret that straddles the cut is seen whole.
_MARGIN = 8192


def sensitive_name(name: str) -> bool:
    """Whether a header, query parameter or body field of this name carries a credential."""
    flat = re.sub(r"[^a-z0-9]", "", name.lower())
    return flat in ("key", "auth", "xkey", "pwd", "sig", "signature") or any(part in flat for part in _SENSITIVE_NAMES)


class Cleaner:
    """`note(code)` records what was removed, without the value. `address(found)` answers what stands for an e-mail
    address where a string is data a step reads (`mark`), or None to remove it."""

    def __init__(self, note, address=None) -> None:
        self._note, self._address = note, address

    def text(self, value: Any, limit: int = MAX_TEXT, mark: bool = False) -> str:
        """Prose from the file (instructions, names, messages)."""
        if not isinstance(value, str):
            return ""
        text = value[: limit + _MARGIN].translate(_UNSTORABLE)
        if SECRET_PATTERN.search(text):
            text = SECRET_PATTERN.sub("[removed]", text)
            self._note("literal_secret")
        if SECRET_REFERENCE.search(text):
            text = SECRET_REFERENCE.sub("[reference removed]", text)
            self._note("secret_reference_removed")
        if EMAIL.search(text):
            def replaced(match: re.Match[str]) -> str:
                found = self._address(match.group(0)) if mark and self._address else None
                if found is not None:
                    return found
                self._note("email_removed")
                return "[email removed]"

            text = EMAIL.sub(replaced, text)
        if len(text) > limit or len(value) > limit + _MARGIN:
            text = text[:limit]
            self._note("truncated")
        return text

    def literal(self, value: str, limit: int = 4000, mark: bool = False) -> str:
        """A string that goes into a step as data: no placeholder may form in it."""
        text = self.text(value, limit, mark)
        while "{{" in text or "}}" in text:
            text = text.replace("{{", "{ {").replace("}}", "} }")
        return text

    def value(self, value: Any, depth: int = 0, mark: bool = False) -> Any:
        """Any JSON value from the file, as data: markers (`$ref`, `$template`) lose their `$`."""
        if depth > 24:
            return None
        if isinstance(value, str):
            return self.literal(value, mark=mark)
        if isinstance(value, bool) or value is None:
            return value
        if isinstance(value, int):
            return value if abs(value) < 2**53 else None
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        if isinstance(value, dict):
            return {self.key(k): self.value(v, depth + 1, mark) for k, v in list(value.items())[:100]}
        if isinstance(value, (list, tuple)):
            return [self.value(v, depth + 1, mark) for v in value[:200]]
        return None

    def key(self, key: Any) -> str:
        return self.literal(str(key), 100).lstrip("$") or "field"

    def identifier(self, value: Any, fallback: str = "unrecognised") -> str:
        """A node type, a service or a model name as the report may show it."""
        text = value if isinstance(value, str) else ""
        if not _IDENTIFIER.fullmatch(text) or SECRET_PATTERN.search(text) or SECRET_REFERENCE.search(text):
            return fallback
        return text

    def node_type(self, value: Any) -> str:
        text = re.sub(r"[^A-Za-z0-9@._/-]", "-", value if isinstance(value, str) else "")[:100]
        if not text or SECRET_PATTERN.search(text) or EMAIL.search(text):
            return "unknown"
        return text

    @staticmethod
    def host(url: str) -> str:
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            return "unknown-host"
        return host if _HOST.fullmatch(host) and not SECRET_PATTERN.search(host) else "unknown-host"

    def url(self, url: str) -> tuple[str, dict[str, str], dict[str, str]]:
        """A literal URL without userinfo and without credential query parameters: `(url, the removed credential
        parameters with their values, other parameters moved out)`. Both are empty when nothing was removed and no
        parameter holds an address (an encoded one would otherwise stay in the draft)."""
        try:
            parts = urlsplit(url)
            netloc = parts.netloc.rsplit("@", 1)[-1]
            pairs = parse_qsl(parts.query, keep_blank_values=True)
        except ValueError:
            return self.literal(url, mark=True), {}, {}
        if netloc != parts.netloc:
            self._note("literal_secret")
        secret = [name for name, value in pairs if value and (sensitive_name(name) or SECRET_PATTERN.search(value))]
        if not secret and not any(EMAIL.search(value) for _, value in pairs):
            return self.literal(urlunsplit(parts._replace(netloc=netloc)), mark=True), {}, {}
        if secret:
            self._note("literal_secret")
        kept = {self.key(n): self.literal(v, mark=True) for n, v in pairs if n not in secret}
        bare = urlunsplit(parts._replace(netloc=netloc, query="", fragment=""))
        return self.literal(bare, mark=True), {self.key(n): v for n, v in pairs if n in secret}, kept
