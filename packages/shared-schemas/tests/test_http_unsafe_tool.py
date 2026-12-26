"""The declaration of `http.request_unsafe`: http.request's contract, offered only while the operator lists hosts, and
covered by what reads an `http.request` step (hosts and secrets)."""

import pytest

from eap_schemas import settings
from eap_schemas.permissions import implied_permissions
from eap_schemas.supervision import secret_sends
from eap_schemas.tools import TOOL_DECLARATIONS, offered_tool_declarations, unsafe_http_hosts

ENV = "EAP_HTTP_UNSAFE_ALLOW_HOSTS"
ID = "http.request_unsafe"


def test_the_declaration_shares_http_requests_contract():
    safe, unsafe = TOOL_DECLARATIONS["http.request"], TOOL_DECLARATIONS[ID]
    assert unsafe.title == "HTTP request (unsafe, internal hosts)"
    # The same arguments without a connection, so `url` is required (both share one base model).
    safe_args, unsafe_args = safe.input_json_schema()["properties"], unsafe.input_json_schema()["properties"]
    assert set(safe_args) - set(unsafe_args) == {"connection", "path"} and set(unsafe_args) < set(safe_args)
    assert unsafe.secret_args is safe.secret_args
    assert unsafe.repeatable_when == safe.repeatable_when and unsafe.result_example == safe.result_example
    assert unsafe.side_effect and not unsafe.external_idempotent
    assert (unsafe.category, unsafe.usable_in) == ("unsafe", "both") and unsafe.summary
    for words in (ENV, "plain text", "approval", "host_not_allowed", "internal service"):
        assert words in unsafe.description, words
    # the reducers and redirect rules are the same text, so the two cannot drift
    assert "REDUCERS:" in unsafe.description and "REDIRECTS:" in unsafe.description


def test_the_strict_tool_does_not_mention_the_unsafe_lists():
    assert "EAP_" not in TOOL_DECLARATIONS["http.request"].description


@pytest.mark.parametrize("value", [None, "", " , "])
def test_without_hosts_the_tool_is_not_offered(monkeypatch, value):
    monkeypatch.delenv(ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(ENV, value)
    assert unsafe_http_hosts() == ()
    assert ID not in offered_tool_declarations() and "http.request" in offered_tool_declarations()


def test_with_hosts_it_is_offered(monkeypatch):
    monkeypatch.setenv(ENV, " erp.test.svc:8069 ,10.0.0.5,")
    assert unsafe_http_hosts() == ("erp.test.svc:8069", "10.0.0.5")
    assert offered_tool_declarations() == TOOL_DECLARATIONS


def test_the_setting_is_declared_for_the_api_and_the_worker():
    setting = settings.declared(ENV)
    assert set(setting.processes) == {"api", "worker"} and setting.default is None


def test_its_steps_hosts_and_secrets_are_read_like_http_requests():
    spec = {"start": "call", "steps": [{
        "id": "call", "type": "tool", "tool_id": ID,
        "input": {"method": "POST", "url": "http://erp.test.svc:8069/x", "headers": {"A": "Bearer secret:erp-key"}},
    }]}
    report = implied_permissions(spec, "workflow").permissions
    assert report.http_hosts and "erp.test.svc" in report.http_hosts[0] and report.secrets == ("erp-key",)
    assert {name for name, _ in secret_sends(spec)} == {"erp-key"}
