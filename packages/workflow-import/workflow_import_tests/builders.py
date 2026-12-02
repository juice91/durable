"""Synthetic source files, written for these tests. Nothing here is taken from a published workflow."""

from __future__ import annotations

import json
from typing import Any

import yaml

from eap_schemas.architect import Allowlist, AllowlistAgent, AllowlistModel, AllowlistTool, compile_workflow
from eap_schemas.workflow_templates import with_agent_ids
from eap_schemas.workflows import WorkflowSpec
from eap_workflow_import import ImportBundle, convert

TOOL_IDS = ("http.request", "workflow.return", "workflow.history", "json.query", "feed.parse", "clock.now")
ALLOWLIST = Allowlist(
    tools=tuple(AllowlistTool(id=i, title=i, description=i) for i in TOOL_IDS),
    models=(AllowlistModel(id="test:echo", provider="test"),),
    default_model="test:echo",
)
BASE = "n8n-nodes-base."
AI = "@n8n/n8n-nodes-langchain."


def node(name: str, kind: str, parameters: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    full = kind if "." in kind else BASE + kind
    return {"id": f"id-{name}", "name": name, "type": full, "typeVersion": 1, "position": [0, 0],
            "parameters": parameters or {}, **extra}


def n8n(nodes: list[dict[str, Any]], links: list[tuple], **extra: Any) -> bytes:
    """`links`: `(source, target)`, `(source, output_index, target)` or `(source, kind, output_index, target)`."""
    connections: dict[str, dict[str, list[list[dict[str, Any]]]]] = {}
    for link in links:
        source, kind, index, target = (
            (link[0], "main", 0, link[1]) if len(link) == 2
            else (link[0], "main", link[1], link[2]) if len(link) == 3 else link
        )
        outputs = connections.setdefault(source, {}).setdefault(kind, [])
        while len(outputs) <= index:
            outputs.append([])
        outputs[index].append({"node": target, "type": kind, "index": 0})
    return json.dumps({"name": "Synthetic flow", "nodes": nodes, "connections": connections, **extra}).encode()


def chain(*nodes: dict[str, Any], **extra: Any) -> bytes:
    return n8n(list(nodes), [(a["name"], b["name"]) for a, b in zip(nodes, nodes[1:])], **extra)


def start() -> dict[str, Any]:
    return node("Start", "manualTrigger")


def dnode(node_id: str, kind: str, parent: str | None = None, **data: Any) -> dict[str, Any]:
    out = {"id": node_id, "type": "custom", "data": {"type": kind, "title": node_id, **data}}
    if parent:
        out["parentId"] = parent
    return out


def dify(nodes: list[dict[str, Any]], links: list[tuple], mode: str = "workflow") -> bytes:
    """`links`: `(source, target)` or `(source, handle, target)`."""
    edges = [
        {"source": link[0], "target": link[-1], "sourceHandle": link[1] if len(link) == 3 else "source"}
        for link in links
    ]
    document = {"app": {"name": "Synthetic app", "mode": mode, "description": "d"}, "kind": "app", "version": "0.3.0",
                "workflow": {"graph": {"nodes": nodes, "edges": edges}}}
    return yaml.safe_dump(document, allow_unicode=True, sort_keys=False).encode()


def run(content: bytes, file_name: str = "flow.json", allowlist: Allowlist = ALLOWLIST) -> ImportBundle:
    bundle = convert(content, file_name=file_name, allowlist=allowlist)
    check(bundle, allowlist)
    return bundle


def check(bundle: ImportBundle, allowlist: Allowlist = ALLOWLIST) -> list[WorkflowSpec]:
    """Every output validates: each agent compiles, and each workflow compiles against the allowlist with them."""
    from eap_schemas.architect import compile_agent

    for agent in bundle.agents:
        compile_agent(agent, allowlist)
    rows = tuple(
        AllowlistAgent(id=a.id, name=a.name, row_id=f"00000000-0000-4000-8000-{n:012d}")
        for n, a in enumerate(bundle.agents, start=1)
    )
    full = allowlist.model_copy(update={"agents": rows})
    return [compile_workflow(with_agent_ids(w, {a.id: a.id for a in bundle.agents}), full) for w in bundle.workflows]


def compiled(bundle: ImportBundle) -> WorkflowSpec:
    (spec,) = check(bundle)
    return spec


def codes(bundle: ImportBundle) -> list[str]:
    return [item.code for item in bundle.report.open_items]


def warned(bundle: ImportBundle) -> set[str]:
    return {w.code for w in bundle.report.warnings}
