"""eap.finish_run tells its caller when a failed run ended `needs_attention` (a side effect still reserved)."""

from __future__ import annotations

import asyncio
import uuid

from eap_run_store import END_EVENT_KEY, PostgresSideEffectStore
from eap_worker.workflow import finish_run_step


def _failed_run(rt, tenant, *, reserved: bool) -> str:
    run_id = uuid.uuid4()
    rt.run_store.create_run(tenant, uuid.uuid4(), 1, "hi", run_id)
    rt.run_store.mark_running(tenant, run_id)
    if reserved:
        PostgresSideEffectStore(rt.engine, tenant, run_id=None).reserve(f"{run_id}:tool")
    rt.event_log.append(tenant, run_id, END_EVENT_KEY, "run_failed", {"status": "failed", "error": "E: boom"})
    return str(run_id)


def test_a_reserved_side_effect_settles_the_failed_finish(worker, tenant):
    run_id = _failed_run(worker, tenant, reserved=True)
    assert asyncio.run(finish_run_step(run_id, tenant, "failed", None, "E: boom")) == "needs_attention"
    assert worker.run_store.get_run(tenant, uuid.UUID(run_id))["status"] == "needs_attention"


def test_a_failed_finish_without_one_returns_none(worker, tenant):
    run_id = _failed_run(worker, tenant, reserved=False)
    assert asyncio.run(finish_run_step(run_id, tenant, "failed", None, "E: boom")) is None
    assert worker.run_store.get_run(tenant, uuid.UUID(run_id))["status"] == "failed"
