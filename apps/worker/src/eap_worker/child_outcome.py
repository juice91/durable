"""A child run with a write of unknown outcome, as its caller sees it.

Such a run ends `needs_attention`. A caller that handed the model an ordinary tool error would let it start the child
again, and the write would go out a second time, so the caller ends `needs_attention` too: `unknown_child` is the
exception that ends it (the direct tool call's `SideEffectOutcomeUnknown`, with the tool and the child run to open).

A caller learns it from the child's result, from the cancel step that ended a stopped child's tree, or from
`eap.child_outcome` where the child left neither (its workflow was cancelled alone, or ended in an error). The new
behaviour is behind the `PATCH` marker: a run whose model already read such a child's tool error replays as recorded.
"""

from __future__ import annotations

import asyncio

from dbos import DBOS

from eap_runtime import SideEffectOutcomeUnknown
from eap_worker.db_retry import DB_STEP_RETRY
from eap_worker.runtime import get_runtime

PATCH = "child-unknown-outcome"


def unknown_child(tool_name: str, child_run_id: str) -> SideEffectOutcomeUnknown:
    """`classify` (eap_worker.errors) names both in the run's error and `run_failed` data."""
    exc = SideEffectOutcomeUnknown(child_run_id)
    exc.tool_name, exc.child_run_id = tool_name, child_run_id
    return exc


@DBOS.step(name="eap.child_outcome", **DB_STEP_RETRY)
async def child_unknown_step(tenant_id: str, child_run_id: str) -> bool:
    """Whether the child ended `needs_attention`, or a side effect of its run tree is still `reserved`."""
    return await asyncio.to_thread(get_runtime().run_store.has_unknown_outcome, tenant_id, child_run_id)
