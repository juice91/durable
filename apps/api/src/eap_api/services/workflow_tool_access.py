"""Authorization of workflows as tools (docs/agents/workflow-tools.md): whoever makes an agent able to run a workflow
must be allowed to `run` that workflow (a role or a runner grant). Asked at publish, restore, a publish approval and a
draft test run; a published run does not ask again (the publish is the authorization; the worker still intersects the
child's grants with the agent run's)."""

from __future__ import annotations

from typing import Any

from eap_api.services import access as acl
from eap_api.services.access import Access


def workflow_tool_ids(spec: Any) -> list[str]:
    """The workflow ids of a stored (or draft) agent spec's `workflow_tools`; malformed entries are left to the spec
    validation, which refuses them."""
    refs = spec.get("workflow_tools") if isinstance(spec, dict) else None
    ids = [r.get("workflow_id") for r in refs or [] if isinstance(r, dict)] if isinstance(refs, (list, tuple)) else []
    return list(dict.fromkeys(i for i in ids if isinstance(i, str)))


def require_workflow_tool_run(access: Access | None, spec: Any) -> None:
    """NotFound / Forbidden for the first referenced workflow the caller may not run."""
    for workflow_id in workflow_tool_ids(spec):
        acl.require(access, "run", "workflow", workflow_id)


__all__ = ["require_workflow_tool_run", "workflow_tool_ids"]
