"""The publish-time `atproto_put_without_read` warning: `com.atproto.repo.putRecord` replaces the whole record, so a
workflow reads it first (`getRecord`) and sends `swapRecord`. Pure checks over a spec; no database."""

from __future__ import annotations

import pytest
from eap_run_store.workflow_checks import WARNING_ATPROTO_PUT_WITHOUT_READ, atproto_put_without_read_warnings
from eap_schemas.workflows import WorkflowSpec

PDS = "https://pds.example.com/xrpc/com.atproto.repo."
EXISTS = {"op": "exists", "left": {"$ref": "input.a"}}
SWAP = {"$template": {"repo": "did:plc:fake", "collection": "app.bsky.actor.profile", "rkey": "self",
                      "record": "{{input.record}}", "swapRecord": "{{input.cid}}"}}
NO_SWAP = {"repo": "did:plc:fake", "collection": "app.bsky.actor.profile", "rkey": "self",
           "record": {"$type": "app.bsky.actor.profile", "description": {"$ref": "input.bio"}}}


def _http(sid: str, url, *, tool: str = "http.request", nxt: str | None = None, **input_) -> dict:
    step = {"id": sid, "type": "tool", "tool_id": tool, "input": {"method": "POST", "url": url, **input_}}
    return step | ({"next": nxt} if nxt else {})


def _read(sid: str = "read", **kw) -> dict:
    return _http(sid, PDS + "getRecord", **kw)


def _put(sid: str = "put", body=NO_SWAP, **kw) -> dict:
    return _http(sid, PDS + "putRecord", json=body, **kw)


def _spec(*steps: dict, start: str | None = None) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {"name": "t", "input_schema": {"type": "object"}, "start": start or steps[0]["id"], "steps": list(steps)})


def _warned(spec: WorkflowSpec) -> list[str]:
    warnings = atproto_put_without_read_warnings(spec)
    assert all(w["code"] == WARNING_ATPROTO_PUT_WITHOUT_READ for w in warnings)
    return [w["path"] for w in warnings]


def test_a_bare_put_record_warns_and_names_both_problems():
    [warning] = atproto_put_without_read_warnings(_spec(_put()))
    assert warning["code"] == "atproto_put_without_read" and warning["path"] == "steps[0]"
    assert "step 'put'" in warning["message"] and "replaces the whole record" in warning["message"]
    assert "no earlier step" in warning["message"] and "has no swapRecord" in warning["message"]


def test_read_first_and_swap_record_is_quiet():
    assert _warned(_spec(_read(nxt="put"), _put(body=SWAP))) == []


def test_create_record_and_other_calls_are_quiet():
    assert _warned(_spec(_http("post", PDS + "createRecord", json=NO_SWAP))) == []
    assert _warned(_spec(_http("save", "https://api.example.com/items/1", json={"a": 1}))) == []
    assert _warned(_spec(_http("save", {"$ref": "input.url"}, json={"a": 1}))) == []  # the address is unknown


def test_a_read_without_swap_record_warns_about_the_swap_only():
    [warning] = atproto_put_without_read_warnings(_spec(_read(nxt="put"), _put()))
    assert "has no swapRecord" in warning["message"] and "no earlier step" not in warning["message"]


def test_a_swap_record_without_a_read_warns_about_the_read_only():
    [warning] = atproto_put_without_read_warnings(_spec(_put(body=SWAP)))
    assert "no earlier step" in warning["message"] and "has no swapRecord" not in warning["message"]


def test_a_read_after_the_put_does_not_count():
    assert _warned(_spec(_put(body=SWAP, nxt="read"), _read())) == ["steps[0]"]


def test_a_read_on_another_path_does_not_count():
    gate = {"id": "route_gate", "type": "branch", "cases": [{"when": EXISTS, "next": "read"}], "default": "put"}
    assert _warned(_spec(gate, _read(), _put(body=SWAP))) == ["steps[2]"]


def test_list_order_does_not_matter_only_the_graph():
    assert _warned(_spec(_put(body=SWAP), _read(nxt="put"), start="read")) == []


@pytest.mark.parametrize(
    "url",
    [PDS + "putRecord", PDS + "putRecord/", PDS + "putRecord?x=1",
     {"$template": "{{input.pds}}/xrpc/com.atproto.repo.putRecord"}],
)
def test_the_address_is_read_from_a_literal_or_a_template(url):
    assert _warned(_spec(_http("put", url, json=NO_SWAP))) == ["steps[0]"]
    get = {"$template": "{{input.pds}}/xrpc/com.atproto.repo.getRecord"}
    assert _warned(_spec(_http("read", get, nxt="put"), _http("put", url, json=SWAP))) == []


def test_the_unsafe_http_tool_is_checked_too():
    assert _warned(_spec(_http("put", PDS + "putRecord", tool="http.request_unsafe", json=NO_SWAP))) == ["steps[0]"]


@pytest.mark.parametrize(
    ("field", "value", "quiet"),
    [
        ("json", {"record": {"$ref": "steps.read.output.json.value"}, "swapRecord": {"$ref": "steps.read.output.json.cid"}}, True),
        ("body", '{"record": {}, "swapRecord": "bafy-fake"}', True),
        ("body", {"$template": '{"swapRecord": "{{steps.read.output.json.cid}}"}'}, True),
        ("body", '{"record": {}}', False),
        # a body built elsewhere cannot be checked: the step must show swapRecord itself
        ("json", {"$ref": "steps.read.output.json"}, False),
        # swapRecord inside the record is not the call's swapRecord
        ("json", {"record": {"swapRecord": "bafy-fake"}}, False),
    ],
)
def test_swap_record_is_looked_for_at_the_top_of_the_body(field, value, quiet):
    spec = _spec(_read(nxt="put"), _http("put", PDS + "putRecord", **{field: value}))
    assert _warned(spec) == ([] if quiet else ["steps[1]"])


def _loop(sid: str, *body: dict) -> dict:
    return {"id": sid, "type": "loop", "max_iterations": 2, "until": EXISTS,
            "body": {"start": body[0]["id"], "steps": list(body)}}


def test_loop_bodies_see_their_own_earlier_steps_and_those_before_the_loop():
    assert _warned(_spec(_read(nxt="each"), _loop("each", _put(body=SWAP)))) == []
    assert _warned(_spec(_loop("each", _read(nxt="put"), _put(body=SWAP)))) == []
    assert _warned(_spec(_loop("each", _put(body=SWAP)))) == ["steps[0].body.steps[0]"]
    # a read inside an earlier loop runs before what follows the loop
    assert _warned(_spec(_loop("each", _read()) | {"next": "put"}, _put(body=SWAP))) == []


def test_a_read_in_a_parallel_branch_runs_before_the_join():
    other = _http("other", "https://api.example.com/x", nxt="put")
    fan = {"id": "fan", "type": "parallel", "branches": ["read", "other"], "join": "put"}
    assert _warned(_spec(fan, _read(), other, _put(body=SWAP))) == []  # `read` has no next: it ends at the join
