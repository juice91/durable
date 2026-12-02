"""Under enforcement a run with no stored grant set (a direct tool run, and any other kind) may use nothing gated
(docs/iam.md, "Runs without a grant set"). With enforcement off, or an engine that keeps no grants, nothing is gated."""

from __future__ import annotations

import json
import uuid

import httpx2
import pytest
from eap_iam.testing import FakeGrantEngine, FakePolicyEngine

from eap_run_store import RUN_KINDS
from eap_worker import grants, guarded_call, http_tool
from worker_tests.conftest import APP_VERSION, event_rows, wait_terminal
from worker_tests.tool_run_helpers import enqueue_tool_run

ARGS = {"method": "POST", "url": "https://hooks.example.com/x", "headers": {"Authorization": "Bearer secret:crm_token"}}


@pytest.fixture
def engine(monkeypatch):
    fake = FakeGrantEngine()
    grants.set_policy_engine(fake)
    # S-1 stays closed without the switch: `openfga` selected, EAP_AGENT_GRANTS_ENFORCE unset.
    monkeypatch.setenv("EAP_IAM_POLICY", "openfga")
    monkeypatch.delenv("EAP_AGENT_GRANTS_ENFORCE", raising=False)
    yield fake
    grants.set_policy_engine(None)


@pytest.fixture
def outbound(worker, monkeypatch):
    """`http.request` allowed on this worker, a stored value for every name, and the requests that left."""
    sent: list[httpx2.Request] = []
    monkeypatch.setitem(worker.__dict__, "allowed_tools", frozenset({"http.request"}))
    monkeypatch.setattr(guarded_call, "secret_lookup", lambda engine, tenant_id: lambda name: "FAKE-token-1")
    transport = httpx2.MockTransport(lambda request: (sent.append(request), httpx2.Response(200, json={}))[1])
    monkeypatch.setattr(http_tool, "new_client", lambda policy, timeout: httpx2.AsyncClient(transport=transport))
    return sent


def _tool_run(worker, client, tenant, run_id=None, create_row=True):
    run_id = enqueue_tool_run(
        client, worker.run_store, tenant_id=tenant, tool_id="http.request", args=ARGS, app_version=APP_VERSION,
        run_id=run_id, create_row=create_row,
    )
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]  # a refusal is the tool's answer, not a failed run
    (result,) = [d for _s, _k, t, d in event_rows(worker.engine, run_id) if t == "tool_result"]
    return run_id, result["content"]


def test_a_direct_tool_run_cannot_use_a_secret_reference_under_enforcement(worker, client, tenant, engine, outbound):
    run_id, content = _tool_run(worker, client, tenant)
    assert content["error"]["code"] == "permission_denied"
    assert content["error"]["message"] == f"run {run_id} is not authorized to use secret crm_token"
    assert outbound == []
    (denial,) = [d for _s, _k, t, d in event_rows(worker.engine, run_id) if t == "permission_denied"]
    assert (denial["reason"], denial["name"], denial["subject_kind"]) == ("not_granted", "crm_token", "run")


def test_a_direct_tool_run_uses_the_secrets_stored_on_it_at_start(worker, client, tenant, engine, outbound):
    run_id = uuid.uuid4()
    worker.run_store.create_tool_run(
        tenant, "http.request", json.dumps(ARGS, sort_keys=True, separators=(",", ":")), run_id,
        grant_set={"enforced": True, "subject": {"kind": "run", "id": str(run_id), "name": str(run_id)},
                   "mcp_servers": [], "secrets": ["crm_token"], "unavailable": False},
    )
    _run_id, content = _tool_run(worker, client, tenant, run_id=run_id, create_row=False)
    assert "error" not in content and [r.headers["authorization"] for r in outbound] == ["Bearer FAKE-token-1"]


def test_a_direct_tool_run_is_unchanged_while_enforcement_is_off(worker, client, tenant, engine, outbound, monkeypatch):
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "0")  # the explicit opt-out under openfga
    run_id, content = _tool_run(worker, client, tenant)
    assert "error" not in content and len(outbound) == 1
    assert worker.run_store.get_grant_set(tenant, run_id) is None


# ------------------------------------------------------------------------------------------ every run kind


def _create_run_of(store, tenant: str, kind: str) -> uuid.UUID:
    """A bare run row of `kind`, as it is before any grant set is computed."""
    run_id, anything = uuid.uuid4(), uuid.uuid4()
    if kind == "agent":
        store.create_run(tenant, anything, 1, "x", run_id)
    elif kind == "tool":
        store.create_tool_run(tenant, "clock.now", "{}", run_id)
    elif kind == "workflow":
        store.create_workflow_run(tenant, anything, 1, "{}", run_id)
    elif kind == "kb_ingest":
        store.create_kb_ingest_run(tenant, anything, "{}", run_id)
    elif kind in ("eval", "kb_source_sync"):
        # These factories validate their targets; the gate only reads the run's stored set.
        store._insert_run(tenant, run_id, kind=kind, input="{}", **(
            {"agent_id": str(anything), "agent_version": 1, "eval_suite_id": str(anything), "eval_suite_hash": "0" * 64}
            if kind == "eval" else {"knowledge_base_id": str(anything)}
        ))
    else:  # a new kind: say how its row is made, and so decide how it is gated
        raise AssertionError(f"run kind {kind!r} is not covered by this guard")
    return run_id


@pytest.mark.parametrize("kind", RUN_KINDS)
def test_every_run_kind_without_a_computed_set_is_refused_secrets_and_servers(worker, tenant, engine, kind):
    run_id = _create_run_of(worker.run_store, tenant, kind)
    assert worker.run_store.get_run(tenant, run_id)["kind"] == kind
    secret = grants.denial_for_secrets(tenant, run_id, ["crm_token"])
    server = grants.denial_for_server(tenant, run_id, "srv-1", "orders")
    assert secret is not None and secret.reason == "not_granted"
    assert server is not None and server.reason == "not_granted"


def test_a_call_with_no_run_or_an_unknown_run_is_refused_under_enforcement(worker, tenant, engine):
    assert grants.denial_for_secrets(tenant, None, ["crm_token"]) is not None
    assert grants.denial_for_secrets(tenant, uuid.uuid4(), ["crm_token"]) is not None


def test_nothing_is_gated_with_an_engine_that_keeps_no_grants(worker, tenant, engine):
    grants.set_policy_engine(FakePolicyEngine())
    run_id = _create_run_of(worker.run_store, tenant, "tool")
    assert grants.run_grants(tenant, run_id) is None
    assert grants.denial_for_secrets(tenant, run_id, ["crm_token"]) is None


def test_an_engine_that_cannot_be_built_refuses_as_unavailable(worker, tenant, engine, monkeypatch):
    grants.set_policy_engine(None)
    monkeypatch.setenv("EAP_IAM_POLICY", "no-such-engine")
    run_id = _create_run_of(worker.run_store, tenant, "tool")
    denial = grants.denial_for_secrets(tenant, run_id, ["crm_token"])
    assert denial is not None and denial.reason == "authz_unavailable"
