"""`workflow.run.wait` and friends: a run asleep past the wait's own deadline has settled for this call."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from eap_api.mcp_control import helpers


@pytest.mark.parametrize(("wake_in", "settled"), [(3600, True), (0.2, False)])
def test_a_wait_returns_early_only_for_a_wake_up_beyond_it(monkeypatch, wake_in, settled):
    run = {"status": "running", "display_status": "sleeping",
           "wake_at": datetime.now(timezone.utc) + timedelta(seconds=wake_in)}

    async def tenant_run(ctx, run_id, *, kind=None):
        return run

    monkeypatch.setattr(helpers, "tenant_run", tenant_run)
    monkeypatch.setattr(helpers, "POLL_SECONDS", 0.05)
    assert asyncio.run(helpers.wait_for_run(None, "r", 0.5))[1] is settled
