"""What can run now: the latest version of every agent and workflow that is not archived, the versions a stored
setting starts (`pins`, which the caller gathers), and every version those pin (agent steps, workflow steps, agent tools,
workflow tools), at every depth. An older version that nothing pins is not live. An archived definition refuses new
runs, so no version of it is."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from eap_run_store.secret_usages import SecretUsageStore
from eap_schemas.workflows import AgentStep, SubWorkflowStep, WorkflowSpec, walk_steps

_AGENT_TOOL_REFS = (("agent", "agent_tools", "agent_id"), ("workflow", "workflow_tools", "workflow_id"))


@dataclass(frozen=True)
class LiveDefinition:
    kind: str  # "agent" | "workflow"
    id: str
    name: str
    version: int
    spec: dict


def _pins(spec: dict, kind: str) -> Iterator[tuple[str, str, int]]:
    """`(kind, id, version)` of what a spec pins. A reference without a version runs the latest one, which is live
    already."""
    if kind == "agent":
        for child, key, id_key in _AGENT_TOOL_REFS:
            refs = spec.get(key)
            for ref in refs if isinstance(refs, list) else []:
                if isinstance(ref, dict) and isinstance(ref.get("version"), int) and isinstance(ref.get(id_key), str):
                    yield child, ref[id_key], ref["version"]
        return
    try:
        parsed = WorkflowSpec.model_validate(spec)
    except ValueError:  # a stored spec that does not parse runs nothing
        return
    for _, step in walk_steps(parsed.steps):
        if isinstance(step, AgentStep) and step.version is not None:
            yield "agent", str(step.agent_id), step.version
        elif isinstance(step, SubWorkflowStep) and step.version is not None:
            yield "workflow", str(step.workflow_id), step.version


def live_definitions(
    store: SecretUsageStore, tenant_id: str, pins: Iterable[tuple[str, str, int]] = ()
) -> list[LiveDefinition]:
    heads = {(d.kind, d.id): d for kind in ("agent", "workflow") for d in store.definitions(tenant_id, kind)}
    todo = [(*key, head.latest_version) for key, head in heads.items() if not head.archived and head.latest_version]
    todo += [(kind, i, v) for kind, i, v in pins if (head := heads.get((kind, i))) is not None and not head.archived]
    found: dict[tuple[str, str, int], LiveDefinition] = {}
    while todo:
        kind, definition_id, version = todo.pop()
        head = heads.get((kind, definition_id))
        if head is None or (kind, definition_id, version) in found:
            continue
        spec: Any = head.versions.get(version)
        if spec is None:
            spec = store.version_spec(tenant_id, kind, definition_id, version)
        if not isinstance(spec, dict):
            continue
        found[(kind, definition_id, version)] = LiveDefinition(kind, definition_id, head.name, version, spec)
        todo += _pins(spec, kind)
    return sorted(found.values(), key=lambda d: (d.kind, d.name, d.id, d.version))


__all__ = ["LiveDefinition", "live_definitions"]
