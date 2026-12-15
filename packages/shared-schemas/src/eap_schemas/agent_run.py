"""The start arguments of the `eap.agent_run` workflow, defined once.

DBOS stores a workflow's inputs and replays them into the new code at a deploy, and the API and the worker deploy at
different times, so `eap_worker.workflow.agent_run`'s signature is frozen: these six positional arguments, in this order.
`AgentRunArgs` is the one place that names them. Every start of the workflow (the API's launcher, the worker's
child starts, the hand-off relaunch, tests) builds one with keywords and passes `*args.positional()`, so a swap of the
two strings (`spec_json`, `input_text`) cannot happen silently and no start repeats the order by hand.

A new per-run option is never a new argument: it is a `RunOptions` field (eap_schemas.run_options) over a nullable `runs`
column, which `start_run_step` reads into the run link (see apps/worker/README.md, "Changing a workflow").
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, kw_only=True)
class AgentRunArgs:
    """Fields in the order of `agent_run(run_id, tenant_id, agent_id, version, spec_json, input_text)`;
    a guard test (apps/worker/worker_tests/test_agent_run_args.py) compares the two."""

    run_id: str
    tenant_id: str
    agent_id: str
    version: int
    spec_json: str | dict[str, Any]
    input_text: str

    def positional(self) -> tuple[str, str, str, int, str | dict[str, Any], str]:
        """The arguments as DBOS stores them: positional, in `agent_run`'s order."""
        return (self.run_id, self.tenant_id, self.agent_id, self.version, self.spec_json, self.input_text)
