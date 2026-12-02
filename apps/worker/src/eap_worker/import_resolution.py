"""What a run that resolves an import's open items may save (docs/workflows/import.md, "Ask the Architect").

The API records which workflow the run was asked about before it starts it. The run's one write, `save_workflow`, is
limited to that workflow; it may not replace a draft somebody else changed meanwhile, and it may add no secret or send
one anywhere new (`eap_schemas.import_resolution.save_problem`)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from sqlalchemy.engine import Engine

from eap_run_store import ImportResolutionStore, WorkflowImportStore
from eap_schemas.import_resolution import keep_input_defaults, save_problem, without_input_defaults

Guard = Callable[[dict[str, Any], "dict[str, Any] | None"], dict[str, Any]]


async def resolution_of(engine: Engine, tenant_id: str, run_id: str) -> dict[str, Any] | None:
    """The resolution this run works on; None for every other run."""
    return await asyncio.to_thread(ImportResolutionStore(engine).for_run, tenant_id, run_id)


def resolution_guard(engine: Engine, tenant_id: str, run_id: str, resolution: dict[str, Any]) -> Guard:
    """The check `save_workflow` makes before it writes, against the row it is about to replace; answers the spec to
    write (the compiled one, keeping the input defaults a person chose)."""

    def check(compiled: dict[str, Any], draft: dict[str, Any] | None) -> dict[str, Any]:
        if resolution["status"] != "running":
            raise ValueError("resolution_ended: this task has ended; nothing more may be saved")
        # The draft the run was asked about, or one this run wrote (a second save, or a replay of this one).
        bare = without_input_defaults(compiled)
        if draft is None or without_input_defaults(draft) not in (
                resolution["baseline_spec"], resolution.get("saved_spec"), bare):
            raise ValueError(
                "changed_since_asked: somebody changed this workflow while you worked; save nothing and say so")
        record = WorkflowImportStore(engine).get(tenant_id, resolution["import_id"])
        if record is None:
            raise ValueError("resolution_ended: the import of this workflow is gone")
        problem = save_problem(compiled, resolution["baseline_spec"], record["report"])
        if problem is not None:
            raise ValueError(problem)
        ImportResolutionStore(engine).mark_saved(tenant_id, run_id, bare)
        return keep_input_defaults(compiled, draft)

    return check


__all__ = ["resolution_guard", "resolution_of"]
