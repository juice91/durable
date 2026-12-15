"""`on_error: continue` does not keep a write that was sent and got no complete answer: the report says so."""

import pytest

from eap_schemas.workflows import walk_steps
from workflow_import_tests.builders import AI, chain, compiled, dify, dnode, n8n, node, run, start, warned

CODE = "lost_write_stops_run"


def flagged(bundle) -> list[str | None]:
    return [w.step_id for w in bundle.report.warnings if w.code == CODE]


def request(method="POST", url="https://api.example.com/items", name="Send", **extra):
    given = {"url": url, **({"method": method} if method else {})}
    return node(name, "httpRequest", given, **extra)


def dify_request(method="post", **data):
    given = {"method": method, "url": "https://api.example.com/items", **data}
    return run(dify([dnode("s", "start", variables=[]), dnode("h", "http-request", **given)], [("s", "h")]), "app.yml")


@pytest.mark.parametrize("setting", [{"continueOnFail": True}, {"onError": "continueRegularOutput"},
                                     {"onError": "continueErrorOutput"}])
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_an_n8n_write_that_continues_on_error_is_flagged(method, setting):
    bundle = run(chain(start(), request(method, **setting)))
    (step,) = compiled(bundle).steps
    assert step.on_error == "continue" and flagged(bundle) == [step.id]
    (warning,) = [w for w in bundle.report.warnings if w.code == CODE]
    assert warning.source_node_type == "n8n-nodes-base.httpRequest"
    assert bundle.report.outcome == "partial"  # a person should look: it is not a harmless warning


@pytest.mark.parametrize("strategy", ["default-value", "fail-branch"])
def test_a_dify_write_that_continues_on_error_is_flagged(strategy):
    bundle = dify_request(error_strategy=strategy)
    (step,) = compiled(bundle).steps
    assert step.on_error == "continue" and flagged(bundle) == [step.id]
    assert bundle.report.outcome == "partial"


@pytest.mark.parametrize("method", ["GET", None])
def test_a_get_is_not_flagged(method):
    bundle = run(chain(start(), request(method, continueOnFail=True)))
    assert CODE not in warned(bundle) and bundle.report.outcome == "lossless"
    assert CODE not in warned(dify_request("get", error_strategy="default-value"))


def test_a_write_without_the_setting_is_not_flagged():
    assert CODE not in warned(run(chain(start(), request())))
    assert CODE not in warned(dify_request())


def test_a_url_known_only_at_run_time_does_not_change_the_answer():
    get = request("GET", name="Get")
    url = "=https://api.example.com/items/{{ $json.id }}"
    write = run(chain(start(), get, request("POST", url, continueOnFail=True)))
    assert flagged(write) == [compiled(write).steps[1].id]
    assert CODE not in warned(run(chain(start(), get, request("GET", url, continueOnFail=True))))


def test_a_method_known_only_at_run_time_becomes_a_todo_and_is_not_flagged():
    bundle = run(chain(start(), request("={{ $json.method }}", continueOnFail=True)))
    assert bundle.report.open_items and CODE not in warned(bundle)
    assert CODE not in warned(dify_request("{{#s.method#}}", error_strategy="default-value"))


def test_a_node_that_became_a_todo_is_not_flagged():
    upload = request(continueOnFail=True)
    upload["parameters"] |= {"sendBody": True, "contentType": "multipart-form-data"}
    assert CODE not in warned(run(chain(start(), upload)))
    body = {"type": "form-data", "data": [{"key": "a", "value": "b"}]}
    assert CODE not in warned(dify_request(body=body, error_strategy="default-value"))


def test_a_step_the_report_drops_for_size_is_not_flagged():
    nodes = [request("GET", name=f"Get {n}") for n in range(120)] + [request(continueOnFail=True)]
    bundle = run(chain(start(), *nodes))
    assert "too_many_steps" in warned(bundle) and CODE not in warned(bundle)


def test_an_n8n_mcp_step_that_continues_on_error_is_flagged():
    params = {"endpointUrl": "https://mcp.example.com/x", "tool": {"__rl": True, "value": "list_items"}}
    kept = run(chain(start(), node("Tracker", AI + "mcpClient", params, continueOnFail=True)))
    (step,) = [s for _, s in walk_steps(compiled(kept).steps)]
    assert flagged(kept) == [step.id]
    assert CODE not in warned(run(chain(start(), node("Tracker", AI + "mcpClient", params))))


def test_a_dify_mcp_step_that_continues_on_error_is_flagged():
    def tool(**data):
        given = {"provider_type": "mcp", "provider_id": "tracker", "tool_name": "list_items", **data}
        return run(dify([dnode("s", "start", variables=[]), dnode("t", "tool", **given)], [("s", "t")]), "app.yml")

    kept = tool(error_strategy="default-value")
    (step,) = compiled(kept).steps
    assert flagged(kept) == [step.id] and CODE not in warned(tool())
