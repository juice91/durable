"""`EAP_AGENT_GRANTS_ENFORCE`: unset follows the policy engine, an explicit value wins (docs/iam.md). Pure."""

import logging

import pytest
from eap_iam import enforcement_active, enforcement_explicit, enforcement_requested, enforcement_warning
from eap_iam.testing import FakeGrantEngine, FakePolicyEngine

CASES = [
    # policy, switch, requested
    ("openfga", None, True),  # unset + openfga: enforced
    ("openfga", "", True),
    ("openaccess", None, False),  # unset + openaccess: unchanged
    (None, None, False),  # no policy selected is openaccess
    ("openfga", "0", False),  # explicit off wins
    ("openfga", "off", False),
    ("openaccess", "1", True),  # explicit on wins
    ("openfga", "1", True),
    ("openfga", "true", True),
]


@pytest.mark.parametrize("policy,switch,requested", CASES)
def test_enforcement_requested_follows_the_policy_unless_the_switch_is_explicit(policy, switch, requested):
    env = {k: v for k, v in {"EAP_IAM_POLICY": policy, "EAP_AGENT_GRANTS_ENFORCE": switch}.items() if v is not None}
    assert enforcement_requested(env) is requested
    assert enforcement_explicit(env) is (None if switch in (None, "") else requested)


def test_the_gates_still_need_an_engine_that_keeps_grants():
    env = {"EAP_IAM_POLICY": "openfga"}
    assert enforcement_active(FakeGrantEngine(), env) is True
    assert enforcement_active(FakePolicyEngine(), env) is False


@pytest.mark.parametrize("policy,switch,mode,warns", [
    ("openfga", "0", "production", True),
    ("openfga", "false", "production", True),
    ("openfga", "0", "dev", False),
    ("openfga", None, "production", False),
    ("openfga", "1", "production", False),
    ("openaccess", "0", "production", False),
])
def test_only_an_explicit_off_under_a_grant_keeping_policy_in_production_warns(policy, switch, mode, warns, caplog):
    env = {"EAP_IAM_POLICY": policy, "EAP_AUTH_MODE": mode}
    if switch is not None:
        env["EAP_AGENT_GRANTS_ENFORCE"] = switch
    message = enforcement_warning(env)
    assert (message is not None) is warns
    if warns:
        assert "EAP_AGENT_GRANTS_ENFORCE" in message and "any tenant secret" in message
        from eap_iam import log_enforcement_warning

        with caplog.at_level(logging.WARNING):
            log_enforcement_warning(env)
        assert any("EAP_AGENT_GRANTS_ENFORCE" in r.getMessage() for r in caplog.records)
