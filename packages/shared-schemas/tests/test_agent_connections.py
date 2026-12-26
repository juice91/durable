"""`AgentSpec.connections` and what a spec's references to connections mean for grants and supervision."""

import pytest

from eap_schemas import AgentSpec, canonical_spec_hash
from eap_schemas.permissions import Permissions, grant_uses, implied_permissions
from eap_schemas.supervision import widening_reasons

PLAIN = {
    "name": "crm-bot", "instructions": "Answer from the CRM.", "model": {"provider": "test", "name": "echo"},
    "tools": ["http.request"], "secrets": ["crm_token"],
}
# Computed on origin/main (395aecda), before `connections` existed.
PLAIN_HASH = "2b5608aac07e8451ddbfc76afd9bd2970403ff0a633472ba7dfdf16823e5c547"


def _spec(**over):
    return AgentSpec.model_validate({**PLAIN, **over})


@pytest.mark.parametrize("over", [{}, {"connections": []}])
def test_an_agent_without_connections_keeps_its_json_and_hash(over):
    spec = _spec(**over)
    assert "connections" not in spec.model_dump(mode="json")
    assert canonical_spec_hash(spec) == PLAIN_HASH


def test_connections_are_kept_and_change_the_hash():
    spec = _spec(connections=["crm", "c" * 100])
    assert spec.model_dump(mode="json")["connections"] == ["crm", "c" * 100]
    assert canonical_spec_hash(spec) != PLAIN_HASH


@pytest.mark.parametrize("bad", [[""], ["c" * 101], ["crm", "crm"], [f"c{i}" for i in range(33)]])
def test_connections_are_bounded_and_unique(bad):
    with pytest.raises(ValueError):
        _spec(connections=bad)


def _http(connection):
    return {"id": "call_crm", "type": "tool", "tool_id": "http.request", "input": {"connection": connection, "path": "/x"}}


def test_an_agent_uses_the_connections_it_lists():
    uses = grant_uses({**PLAIN, "connections": ["crm"]}, "agent")
    assert uses.connections == ("crm",) and uses and not uses.dynamic
    assert implied_permissions({**PLAIN, "connections": ["crm"]}, "agent").permissions.connections == ("crm",)


def test_a_connection_alone_is_something_to_grant():
    assert grant_uses({"connections": ["crm"]}, "agent")


@pytest.mark.parametrize("steps", [
    [_http("crm")],
    [{"id": "each_item", "type": "loop", "body": [_http("crm")]}],
])
def test_a_workflow_uses_the_connections_of_its_http_steps(steps):
    assert grant_uses({"steps": steps}, "workflow").connections == ("crm",)


def test_a_computed_connection_name_is_dynamic_and_adds_nothing():
    report = implied_permissions({"steps": [_http({"$ref": "input.service"})]}, "workflow")
    assert report.permissions.connections == () and report.dynamic
    assert report.dynamic_paths == ("steps[0].input.connection",)


def test_another_tools_input_field_named_connection_grants_nothing():
    step = {"id": "note", "type": "tool", "tool_id": "clock.now", "input": {"connection": "crm"}}
    assert grant_uses({"steps": [step]}, "workflow").connections == ()


def test_the_permissions_block_omits_an_empty_list():
    assert Permissions().model_dump(mode="json") == {}
    assert Permissions(connections=("crm",)).model_dump(mode="json") == {"connections": ["crm"]}


def test_supervision_reports_a_new_connection():
    assert "uses a new connection: crm" in widening_reasons([{"steps": []}], [{"steps": [_http("crm")]}])
    assert widening_reasons([{"steps": [_http("crm")]}], [{"steps": [_http("crm")]}]) == []
