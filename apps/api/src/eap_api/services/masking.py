"""The one masker for what the MCP control endpoint reads back (docs/mcp-control.md, "Masking").

A stored value is masked (`mask_stored_value`: secret references and values under credential names), then its text is
cleared of credential-looking parts (`redact`). Mask before any cut: cut JSON no longer parses. Only the answer is
masked: what is stored, and what the REST API gives Studio, stays as it was.

The helpers below `mask_fields` say which parts of one answer shape hold run content, so that the shape stays."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from typing import Any

from eap_observability.redaction import redact
from eap_secrets.redaction import mask_stored_value


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value, max_length=sys.maxsize)
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def mask_value(value: Any) -> Any:
    return _scrub(mask_stored_value(value))


def mask_fields(record: Mapping[str, Any], *names: str) -> dict[str, Any]:
    """`record` with each of `names` it has masked."""
    return {**record, **{name: mask_value(record[name]) for name in names if name in record}}


def mask_run_values(run: Mapping[str, Any]) -> dict[str, Any]:
    """The `RunService.run_json` shape with what a run was given and gave back masked."""
    return mask_fields(run, "input", "output", "output_json", "error", "request_context")


def _mask_strings(value: Any) -> Any:
    """Every string inside `value` masked (the shape and the keys stay): a card is text the model wrote around facts the
    platform read, and a name or a reason may carry a credential."""
    if isinstance(value, str):
        return mask_value(value)
    if isinstance(value, dict):
        return {k: _mask_strings(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_strings(v) for v in value]
    return value


def mask_approval(item: Mapping[str, Any]) -> dict[str, Any]:
    """An inbox item (`ApprovalService.list`). `resume_schema` and `grants` name fields and resources, no values. An
    operation call's `card` has every string in it masked; its `card_hash` (the stored card's, which the approver sends
    back) stays as it is."""
    out = mask_fields(item, "args", "prompt", "summary", "comment", "resume_data")
    if isinstance(out.get("card"), dict):
        out["card"] = _mask_strings(out["card"])
    if out.get("asked_by"):
        out["asked_by"] = mask_fields(out["asked_by"], "reason", "task")
    return out


def mask_eval_result(result: Mapping[str, Any]) -> dict[str, Any]:
    """One case result. Outcomes are keyed by evaluator name, so each is masked by what is in it, not by that name."""
    out = mask_fields(result, "output", "evaluator_failures")
    for kind in ("assertions", "scores", "labels"):
        if out.get(kind):
            out[kind] = {name: mask_value(outcome) for name, outcome in out[kind].items()}
    return out

