"""What the model providers report about tool calling, for the warnings of an Architect publish or restore.

The worker's side of eap_api.model_discovery.tool_calling_reports (the control plane and the worker do not import
each other): LiteLLM's `GET <root>/model/info` and Cloudflare's model catalogue, parsed by eap_schemas.tool_calling.
Best effort: a provider that does not answer reports nothing, and the publish warns that support is unknown. Blocking;
call it before the publish transaction, so no row is locked while a provider is asked.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote

from eap_schemas import settings as platform_settings
from eap_schemas.tool_calling import cloudflare_function_calling, gateway_tool_calling

log = logging.getLogger("eap_worker.tool_calling_reports")

TIMEOUT_S = 5.0
MAX_BYTES = 5_000_000
CLOUDFLARE_PAGE_SIZE = 100
CLOUDFLARE_MAX_PAGES = 5


def _get_json(url: str, headers: Mapping[str, str]) -> Any:
    request = urllib.request.Request(url, headers=dict(headers))
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:  # noqa: S310 - operator-set or fixed URL
        return json.loads(response.read(MAX_BYTES))


def _litellm() -> dict[str, bool]:
    base = platform_settings.get("EAP_LITELLM_BASE_URL") or platform_settings.get("OPENAI_BASE_URL")
    key = platform_settings.get("EAP_LITELLM_API_KEY") or platform_settings.get("LITELLM_API_KEY")
    if not base or not key:
        return {}
    root = str(base).rstrip("/").removesuffix("/v1")
    return gateway_tool_calling(_get_json(f"{root}/model/info", {"Authorization": f"Bearer {key}"}))


def _cloudflare() -> dict[str, bool]:
    token = platform_settings.get("CLOUDFLARE_API_TOKEN") or platform_settings.get("EAP_CLOUDFLARE_API_TOKEN")
    account = platform_settings.get("EAP_CLOUDFLARE_ACCOUNT_ID")
    if not token or not account:
        return {}
    headers = {"Authorization": f"Bearer {token}"}
    gateway = platform_settings.get("EAP_CLOUDFLARE_GATEWAY_ID")
    if gateway:
        headers["cf-aig-gateway-id"] = str(gateway)
    found: dict[str, bool] = {}
    for page in range(1, CLOUDFLARE_MAX_PAGES + 1):
        body = _get_json(
            f"https://api.cloudflare.com/client/v4/accounts/{quote(str(account), safe='')}/ai/models/search"
            f"?task=Text%20Generation&per_page={CLOUDFLARE_PAGE_SIZE}&page={page}", headers)
        rows = body.get("result") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            break
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("name"), str):
                support = cloudflare_function_calling(row)
                if support is not None:
                    found[row["name"]] = support
        if len(rows) < CLOUDFLARE_PAGE_SIZE:
            break
    return found


def tool_calling_reports() -> Callable[[str, str], bool | None]:
    """Fetch every configured provider's reports; `(provider, name)` -> True, False or None."""
    reports: dict[tuple[str, str], bool] = {}
    for provider, fetch in (("litellm", _litellm), ("cloudflare", _cloudflare)):
        try:
            reports.update({(provider, name): support for name, support in fetch().items()})
        except Exception as exc:  # noqa: BLE001 - best effort; no detail: it may carry a URL
            log.warning("tool calling lookup failed provider=%s: %s", provider, type(exc).__name__)
    return lambda provider, name: reports.get((provider, name))
