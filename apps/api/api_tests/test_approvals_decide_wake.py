"""`eap_api.approvals.decide(..., notify=False, in_transaction=...)` and `wake(...)`: a decision that carries out a change
in the approver's request is recorded first and wakes the run only after the change is made."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from eap_api.approvals import decide, wake
from eap_api.launcher import DBOSRunLauncher, LauncherSettings

from .run_helpers import requires_pg
from .test_approvals_api import api, fake, waiting_tool_call, waiting_step  # noqa: F401 - fixtures

pytestmark = requires_pg


def _launcher(fake):
    return DBOSRunLauncher(LauncherSettings("postgresql://unused/x", "dbos", "m1-test"), client=fake)


def _decide(app, fake, tenant, run_id, **kw):
    _, event_log = app.state.run_stores
    return decide(
        event_log, _launcher(fake), tenant_id=tenant, run_id=run_id, kind="tool", key="call_1", decision="approved",
        decided_by="alice", comment=None, **kw)


def test_decide_without_notify_does_not_wake(api, fake):  # noqa: F811
    client, app, tenant_of = api
    tenant, headers = tenant_of()
    run_id, _ = waiting_tool_call(client, app, tenant, headers)
    result = _decide(app, fake, tenant, run_id, notify=False)
    assert (result.outcome, result.waiting, result.notified) == ("created", True, False)
    assert result.event is not None and result.event.type == "tool_approved"
    assert fake.sent == []


def test_wake_sends_the_nudge_once(api, fake):  # noqa: F811
    client, app, tenant_of = api
    tenant, headers = tenant_of()
    run_id, _ = waiting_tool_call(client, app, tenant, headers)
    _decide(app, fake, tenant, run_id, notify=False)
    _, event_log = app.state.run_stores
    assert wake(_launcher(fake), event_log, tenant_id=tenant, run_id=run_id, kind="tool", key="call_1",
                decision="approved") is True
    assert fake.sent == [(str(run_id), {"tool_call_id": "call_1", "decision": "approved"}, f"tool_approval:{run_id}")]


def test_a_failed_wake_is_false_and_the_decision_stands(api, fake):  # noqa: F811
    client, app, tenant_of = api
    tenant, headers = tenant_of()
    run_id, _ = waiting_tool_call(client, app, tenant, headers)
    _decide(app, fake, tenant, run_id, notify=False)

    class Broken:
        def notify_tool_approval(self, **kw):
            raise ConnectionError("queue unreachable")

    _, event_log = app.state.run_stores
    assert wake(Broken(), event_log, tenant_id=tenant, run_id=run_id, kind="tool", key="call_1",
                decision="approved") is False
    assert event_log.get_event(tenant, run_id, "tool:call_1:approval:decision") is not None


def test_decide_with_notify_is_unchanged_and_the_hook_runs_in_its_transaction(api, fake):  # noqa: F811
    client, app, tenant_of = api
    tenant, headers = tenant_of()
    run_id, _ = waiting_tool_call(client, app, tenant, headers)
    seen = []
    result = _decide(app, fake, tenant, run_id, in_transaction=lambda session: seen.append(session))
    assert (result.outcome, result.notified) == ("created", True) and len(seen) == 1
    assert len(fake.sent) == 1
    again = _decide(app, fake, tenant, run_id, in_transaction=lambda session: seen.append(session))
    assert again.outcome == "exists" and len(seen) == 1 and len(fake.sent) == 1


def test_a_failing_hook_raises_and_records_nothing(api, fake):  # noqa: F811
    client, app, tenant_of = api
    tenant, headers = tenant_of()
    run_id, _ = waiting_tool_call(client, app, tenant, headers)

    def hook(session):
        raise RuntimeError("no claim")

    with pytest.raises(RuntimeError):
        _decide(app, fake, tenant, run_id, in_transaction=hook)
    _, event_log = app.state.run_stores
    assert event_log.get_event(tenant, run_id, "tool:call_1:approval:decision") is None and fake.sent == []


def test_a_hook_is_for_a_tool_call_only(api, fake):  # noqa: F811
    client, app, tenant_of = api
    tenant, headers = tenant_of()
    run_id = waiting_step(client, app, tenant, headers)
    _, event_log = app.state.run_stores
    with pytest.raises(ValueError):
        decide(event_log, _launcher(fake), tenant_id=tenant, run_id=run_id, kind="step", key="approve",
               decision="approved", decided_by="alice", comment=None, in_transaction=lambda s: None)
