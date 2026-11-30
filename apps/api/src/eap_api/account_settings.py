"""Settings of connected accounts, read from the environment (docs/configuration.md):

- `EAP_EXTERNAL_BASE_URL` (shared with external access): the public origin a provider sends the browser back to;
- `EAP_ACCOUNT_RETURN_URLS`: `name=https://…` pairs, comma separated: the pages a connect attempt may end on. A
  caller names one (`studio`, `bot`); it never gives an address."""

from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import urlsplit

from eap_schemas import settings as platform_settings

from eap_api.external_settings import external_base_url

RETURN_URLS_ENV = "EAP_ACCOUNT_RETURN_URLS"
CALLBACK_PATH = "/api/v1/oauth/callback"
_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_LOOPBACK = ("localhost", "127.0.0.1", "::1")


class AccountSettingsError(RuntimeError):
    """A malformed setting; the API refuses to start."""


def return_urls(env: Mapping[str, str] | None = None) -> dict[str, str]:
    found: dict[str, str] = {}
    for entry in (platform_settings.get(RETURN_URLS_ENV, env) or "").split(","):
        if not entry.strip():
            continue
        name, separator, url = entry.strip().partition("=")
        try:
            parts = urlsplit(url)
            ok = (
                bool(separator) and _NAME.match(name) is not None and bool(parts.hostname)
                and (parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOOPBACK))
                and not (parts.fragment or parts.username or parts.password)
            )
        except ValueError:
            ok = False
        if not ok:
            raise AccountSettingsError(
                f"{RETURN_URLS_ENV} takes name=https://… pairs (http only for localhost; no credentials or fragment)"
            )
        found[name] = url
    return found


def redirect_uri(env: Mapping[str, str] | None = None) -> str | None:
    """The address to register with a provider, or None when the public address is not set."""
    base = external_base_url(env)
    return None if base is None else base + CALLBACK_PATH
