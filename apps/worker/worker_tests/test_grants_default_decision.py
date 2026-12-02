"""The worker reaches the same enforcement decision as the API (`eap_iam.enforcement_requested`): unset follows the
policy, an explicit value wins (docs/iam.md, "Turning it on"). DB-free: a run id of None needs no stored set."""

from __future__ import annotations

import pytest
from eap_iam.testing import FakeGrantEngine

from eap_worker import grants


@pytest.fixture(autouse=True)
def _engine():
    grants.set_policy_engine(FakeGrantEngine())
    yield
    grants.set_policy_engine(None)


@pytest.mark.parametrize("policy,switch,enforced", [
    ("openfga", None, True), ("openaccess", None, False), ("openfga", "0", False), ("openfga", "1", True),
])
def test_the_worker_gates_follow_the_policy_unless_the_switch_is_explicit(monkeypatch, policy, switch, enforced):
    monkeypatch.setenv("EAP_IAM_POLICY", policy)
    if switch is None:
        monkeypatch.delenv("EAP_AGENT_GRANTS_ENFORCE", raising=False)
    else:
        monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", switch)
    found = grants.run_grants("tenant-x", None)
    assert (found is not None) is enforced
    if enforced:
        assert found.secrets == frozenset() and found.mcp_servers == frozenset()  # no stored set: empty, so refused
