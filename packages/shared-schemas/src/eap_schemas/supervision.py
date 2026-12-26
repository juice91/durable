"""Supervision of a Bot (docs/agents/supervision.md): the `supervision` section of an agent spec, the workflow
management capability that goes with it, and what "a change widens what runs can use" means.

A Bot is a long-lived agent that supervises Routines: published workflows and their schedules. The section says when a
person is asked before the Bot changes them, and what the follow-up features (supervision queries, auto-pause, digest)
and a Bot backend do afterwards. Only `change_approval` is enforced today; the rest is validated and stored.

Every default is the stricter or quieter choice, and a section that says only defaults is the same as no section, so
the JSON and `canonical_spec_hash` of every stored spec stay as they were.

`widening_reasons` compares the footprint of the workflow specs that would run with the footprint of the ones that run
now, on the same extractor the agent-bound grants use (`eap_schemas.permissions.implied_permissions`, behind
`AgentGrantService.plan`), and adds what grants do not list: hosts of `http.request` steps, which secret goes to which
host, tools, agents and sub-workflows, values computed at run time, and workflows that wait for a person. A change with
any reason always needs approval, whatever `change_approval` says. Pure: no I/O."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator, model_validator

from eap_schemas._omit import OmitNoneModel
from eap_schemas.http_request import HTTP_TOOL_IDS
from eap_schemas.permissions import _host_of, _strings, _walk, implied_permissions
from eap_schemas.secrets import is_secret_ref

# The capability: an agent that lists this tool id also gets the `workflows__*` management tools (the worker's
# `eap_worker.workflow_management`), authorised by the API as the principal of the run.
WORKFLOW_MANAGEMENT_TOOL_ID = "workflows.manage"
WORKFLOW_MANAGEMENT_ACTIONS: tuple[str, ...] = (
    "list", "get", "runs", "run_detail", "ask_architect", "save_draft", "validate", "publish", "run_now",
    "schedule_list", "schedule_create", "schedule_pause", "schedule_resume", "schedule_delete",
)
# The actions that may need a person's approval first (publishing, activating, and running with a secret reference).
WORKFLOW_MANAGEMENT_GATED_ACTIONS: tuple[str, ...] = ("publish", "schedule_create", "schedule_resume", "run_now")
WORKFLOW_MANAGEMENT_TOOL_PREFIX = "workflows__"
WORKFLOW_MANAGEMENT_TOOL_NAMES: frozenset[str] = frozenset(
    {"workflows__manage", *(WORKFLOW_MANAGEMENT_TOOL_PREFIX + a for a in WORKFLOW_MANAGEMENT_ACTIONS)}
)

ChangeApproval = Literal["every_change", "first_publish"]
NotifyEvent = Literal["attention", "failure", "approval_needed"]
NOTIFY_EVENTS: tuple[NotifyEvent, ...] = ("attention", "failure", "approval_needed")
MAX_PAUSE_AFTER = 20
_TIME = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


class DigestSpec(OmitNoneModel):
    """A daily summary at a wall-clock time of one time zone."""

    time: str
    timezone: str = Field(min_length=1, max_length=64)

    @field_validator("time")
    @classmethod
    def _time(cls, value: str) -> str:
        if not _TIME.fullmatch(value):
            raise ValueError("time must be HH:MM (00:00 to 23:59)")
        return value

    @field_validator("timezone")
    @classmethod
    def _timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError, OSError):
            raise ValueError("timezone must be an IANA name such as UTC or Asia/Taipei") from None
        return value


class OnFailureSpec(OmitNoneModel):
    """What happens when a Routine keeps failing."""

    mode: Literal["notify_only", "pause_after"] = "notify_only"
    failures: int | None = Field(default=None, ge=1, le=MAX_PAUSE_AFTER)

    @model_validator(mode="after")
    def _count(self) -> OnFailureSpec:
        if self.mode == "pause_after" and self.failures is None:
            raise ValueError(f"pause_after needs 'failures' (1 to {MAX_PAUSE_AFTER})")
        if self.mode != "pause_after" and self.failures is not None:
            raise ValueError("'failures' is only used with mode pause_after")
        return self


class SupervisionSpec(OmitNoneModel):
    change_approval: ChangeApproval = "every_change"
    notify_on: tuple[NotifyEvent, ...] = NOTIFY_EVENTS
    digest: DigestSpec | None = None
    on_failure: OnFailureSpec = Field(default_factory=OnFailureSpec)

    @field_validator("notify_on")
    @classmethod
    def _notify(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("notify_on lists an event twice")
        return tuple(e for e in NOTIFY_EVENTS if e in value)  # one order, so equal settings hash the same

    def is_default(self) -> bool:
        return self == SupervisionSpec()


def effective_supervision(spec: Any) -> SupervisionSpec:
    """The settings of an agent spec (the model, or its stored JSON): the section, else the defaults."""
    section = spec.get("supervision") if isinstance(spec, dict) else getattr(spec, "supervision", None)
    if section is None:
        return SupervisionSpec()
    return section if isinstance(section, SupervisionSpec) else SupervisionSpec.model_validate(section)


# ------------------------------------------------------------------------------------------ "widens"

PERSON_STEP_TYPES = frozenset({"approval", "input"})
# Tools that use nothing outside the run's own values: adding one widens nothing.
_INERT_TOOLS = frozenset({"workflow.return"})
_COMPUTED_SECRET = re.compile(r"secret:\{")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _versioned(ref: str, version: Any) -> str:
    return ref if version is None else f"{ref} version {version}"


def _footprint(specs: Iterable[dict[str, Any]]) -> dict[str, set[str]]:
    """What the workflow specs reach, as reason prefix -> names."""
    found: dict[str, set[str]] = {
        "uses a new secret": set(), "uses a new connection": set(), "uses a new MCP server": set(), "calls a new MCP tool": set(), "uses a new tool": set(),
        "reaches a new host": set(), "runs a new agent": set(), "runs a new workflow": set(),
        "sends": set(), "computes a new value at run time": set(),
    }
    for spec in specs:
        report = implied_permissions(spec, "workflow").permissions
        found["uses a new secret"].update(report.secrets)
        found["uses a new connection"].update(report.connections)
        found["uses a new MCP server"].update(m.server for m in report.mcp)
        found["uses a new tool"].update(t for t in report.tools if t not in _INERT_TOOLS)
        found["reaches a new host"].update(report.http_hosts)
        found["runs a new agent"].update(_versioned(a.agent_id, a.version) for a in report.agents)
        for path, node in _walk(spec.get("steps"), "steps"):
            if node.get("type") == "workflow" and isinstance(node.get("workflow_id"), str):
                found["runs a new workflow"].add(_versioned(node["workflow_id"], node.get("version")))
            if node.get("type") == "mcp_tool" and isinstance(node.get("server"), str):
                found["calls a new MCP tool"].add(f"{node['server']}/{node.get('tool')}")
            template = node.get("$template")
            if template is not None and _COMPUTED_SECRET.search(_json(template)):
                found["computes a new value at run time"].add(f"secret name {_json(template)}")
            if node.get("type") == "tool" and node.get("tool_id") in HTTP_TOOL_IDS:
                _http_footprint(node.get("tool_id"), node.get("input"), path, found)
    return found


def _http_footprint(tool_id: str, args: Any, path: str, found: dict[str, set[str]]) -> None:
    args = args if isinstance(args, dict) else {}
    secrets: set[str] = set()
    for _path, text in _strings(args):
        name = is_secret_ref(text)
        if name is not None:
            secrets.add(name)
        else:
            secrets.update(re.findall(r"secret:([a-z][a-z0-9_.-]{0,63})", text))
    source = args.get("body_from_url") if isinstance(args.get("body_from_url"), dict) else None
    urls = [args.get("url")] + ([] if source is None else [source.get("url")])
    targets: list[str] = []
    for url in urls:
        host = _host_of(url, tool_id) if isinstance(url, str) else None
        if host is not None:
            targets.append(host)
        elif url is not None:
            computed = f"url {_json(url)}"
            found["computes a new value at run time"].add(computed)
            targets.append(computed)
    allowed = [] if source is None else source.get("allowed_hosts")
    for host in allowed if isinstance(allowed, list) else []:
        if isinstance(host, str):
            targets.append(host.lower())
        else:
            found["computes a new value at run time"].add(f"allowed host {_json(host)}")
    # Headers and a query computed at run time: a string that comes out as `secret:<name>` is resolved when it is sent.
    for field in ("headers", "query"):
        if any(str(key).startswith("$") for _path, node in _walk(args.get(field)) for key in node):
            found["computes a new value at run time"].add(f"{field} {_json(args[field])}")
    found["reaches a new host"].update(t for t in targets if not t.startswith("url "))
    found["sends"].update(f"{secret}\x00{target}" for secret in secrets for target in targets)


def secret_sends(spec: dict[str, Any]) -> set[tuple[str, str]]:
    """The `(secret name, destination)` pairs of a workflow spec's `http.request` steps; a URL computed at run time is a
    destination of its own."""
    return {tuple(pair.split("\x00", 1)) for pair in _footprint([spec])["sends"]}  # type: ignore[misc]


def computed_secret_names(spec: dict[str, Any]) -> set[str]:
    """The templates of a workflow spec that build a secret's name at run time."""
    return {n for n in _footprint([spec])["computes a new value at run time"] if n.startswith("secret name ")}


def _waits_for_a_person(specs: list[dict[str, Any]]) -> bool:
    return any(
        node.get("type") in PERSON_STEP_TYPES and "id" in node
        for spec in specs for _path, node in _walk(spec.get("steps"), "steps")
    )


def widening_reasons(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[str]:
    """Why running `new` (a workflow spec and the specs of the workflows it runs) widens what runs can use compared with
    `old` (the same for what runs now; empty: nothing does). Each reason is one sentence; empty means it does not."""
    before, after = _footprint(old), _footprint(new)
    reasons: list[str] = []
    for prefix, names in after.items():
        if prefix != "sends":
            reasons += [f"{prefix}: {name}" for name in sorted(names - before[prefix])]
    for pair in sorted(after["sends"] - before["sends"]):
        secret, target = pair.split("\x00", 1)
        # A new secret or a new host already has its own line; this one is a known secret going somewhere new.
        if secret in before["uses a new secret"] and (target in before["reaches a new host"] or target.startswith("url ")):
            reasons.append(f"sends secret {secret} to a new host: {target}")
    if _waits_for_a_person(old) and [_json(s) for s in old] != [_json(s) for s in new]:
        reasons.append("changes a workflow that has a step waiting for a person")
    return reasons


__all__ = [
    "ChangeApproval", "DigestSpec", "MAX_PAUSE_AFTER", "NOTIFY_EVENTS", "NotifyEvent", "OnFailureSpec",
    "SupervisionSpec", "WORKFLOW_MANAGEMENT_ACTIONS", "WORKFLOW_MANAGEMENT_GATED_ACTIONS",
    "WORKFLOW_MANAGEMENT_TOOL_ID", "WORKFLOW_MANAGEMENT_TOOL_NAMES", "WORKFLOW_MANAGEMENT_TOOL_PREFIX",
    "effective_supervision", "computed_secret_names", "secret_sends", "widening_reasons",
]
