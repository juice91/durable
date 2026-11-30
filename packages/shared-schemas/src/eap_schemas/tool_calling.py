"""Which models call tools, and which agent specs need one that does.

A model that cannot call tools still answers: its runs hold messages only and the agent seems to refuse its job. So
publishing an agent that has tools says so (eap_run_store.agent_checks), and GET /api/v1/models reports it.

Support is True, False or None (unknown), from the first of:

1. the operator's declaration, EAP_TOOL_CALLING_MODELS (`provider:name` or `provider:*`, comma separated): True. It
   is the operator's knowledge of their own gateway, so it wins over what the provider reports;
2. what the provider reports (Cloudflare's catalogue, LiteLLM's `supports_function_calling`), True or False;
3. a static table of the model families where it is certain: True.

Pure: no I/O but the setting. The callers fetch what providers report.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from eap_schemas import settings as platform_settings
from eap_schemas.embedding_policy import model_listed

TOOL_CALLING_MODELS_ENV = "EAP_TOOL_CALLING_MODELS"

# Anthropic: the Claude 3, 4 and 5 generations, under either naming (claude-3-5-..., claude-opus-5-5). The scripted
# `test:*` models are the platform's own. Cloudflare: models whose catalogue row may leave the property out.
STATIC_TOOL_CALLING: dict[str, re.Pattern[str]] = {
    "anthropic": re.compile(r"^claude-(3|4|5|opus|sonnet|haiku|fable)"),
    "test": re.compile(r"."),
    "cloudflare": re.compile(r"^@cf/deepseek-ai/deepseek-v4\.1-flash-1017$"),
}


def tool_calling_support(
    provider: str, name: str, reported: bool | None = None, *, env: Mapping[str, str] | None = None,
) -> bool | None:
    """Whether `provider:name` calls tools (see the module docstring). `reported` is the provider's own answer."""
    if model_listed(platform_settings.get(TOOL_CALLING_MODELS_ENV, env), f"{provider}:{name}"):
        return True
    if reported is not None:
        return reported
    pattern = STATIC_TOOL_CALLING.get(provider)
    return True if pattern is not None and pattern.match(name) else None


def gateway_tool_calling(body: Any) -> dict[str, bool]:
    """`model_name` -> `supports_function_calling` out of a LiteLLM /model/info body; a model without a yes or no is
    left out. Several deployments of one model are ANDed: a request may land on any of them. An unexpected body is {}."""
    rows = body.get("data") if isinstance(body, dict) else None
    out: dict[str, bool] = {}
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or not isinstance(row.get("model_info"), dict):
            continue
        name, flag = row.get("model_name"), row["model_info"].get("supports_function_calling")
        if isinstance(name, str) and isinstance(flag, bool):
            out[name] = out.get(name, True) and flag
    return out


def cloudflare_function_calling(row: Mapping[str, Any]) -> bool | None:
    """`function_calling` of one Workers AI catalogue row: `properties` is a list of {property_id, value} (values
    are strings); a plain dict is accepted too."""
    properties = row.get("properties")
    value: Any = None
    if isinstance(properties, dict):
        value = properties.get("function_calling")
    elif isinstance(properties, list):
        for item in properties:
            if isinstance(item, dict) and item.get("property_id") == "function_calling":
                value = item.get("value")
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return value if isinstance(value, bool) else None


def spec_tool_uses(spec: Any) -> list[str]:
    """The kinds of tools a run of this AgentSpec offers its model, in words (empty: it needs none)."""
    output = spec.output
    working = spec.memory.working if spec.memory is not None else None
    uses = (
        ("built-in tools", spec.tools),
        ("MCP tools", spec.mcp_tools),
        ("agents as tools", spec.agent_tools),
        ("workflows as tools", spec.workflow_tools),
        ("knowledge search", spec.knowledge_bases),
        ("working memory", working is not None and not working.read_only),
        ("structured output", output is not None and output.effective_mode() == "tool"),
    )
    return [label for label, used in uses if used]
