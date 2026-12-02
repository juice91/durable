"""One synthetic fixture per row of the design's n8n mapping (docs/workflow-import.md)."""

import pytest

from eap_schemas.workflows import (
    AgentStep,
    BranchStep,
    ForeachStep,
    InputStep,
    SleepStep,
    ToolStep,
    TODO_TOOL_ID,
    walk_steps,
)
from workflow_import_tests.builders import AI, chain, codes, compiled, n8n, node, run, start, warned


def tools(spec):
    return [s.tool_id for _, s in walk_steps(spec.steps) if isinstance(s, ToolStep)]


def only(spec, kind):
    found = [s for _, s in walk_steps(spec.steps) if isinstance(s, kind)]
    assert len(found) == 1, [s.type for _, s in walk_steps(spec.steps)]
    return found[0]


def http(name="Get", url="https://api.example.com/items", **params):
    return node(name, "httpRequest", {"url": url, "method": "GET", **params})


def test_an_http_request_becomes_http_request_with_references():
    bundle = run(chain(start(), http(), http(
        "Post", "=https://api.example.com/items/{{ $json.id }}", method="POST", sendBody=True, specifyBody="json",
        jsonBody='={"name": "{{ $json.name }}"}', sendQuery=True,
        queryParameters={"parameters": [{"name": "first", "value": "={{ $node[\"Get\"].json.first }}"}]},
        sendHeaders=True, headerParameters={"parameters": [{"name": "Accept", "value": "application/json"}]})))
    spec = compiled(bundle)
    get, post = spec.steps
    assert tools(spec) == ["http.request", "http.request"] and get.input["method"] == "GET" and get.next == post.id
    assert post.input["url"] == {"$template": f"https://api.example.com/items/{{{{ steps.{get.id}.output.json.id }}}}"}
    assert post.input["query"] == {"first": {"$ref": f"steps.{get.id}.output.json.first"}}
    assert post.input["json"] == {"name": {"$template": f"{{{{ steps.{get.id}.output.json.name }}}}"}}
    assert post.input["headers"] == {"Accept": "application/json"}
    assert bundle.report.outcome == "lossless" and bundle.report.open_items == ()


def test_authentication_becomes_a_secret_reference_the_report_asks_for():
    bundle = run(chain(start(), http(authentication="genericCredentialType", genericAuthType="httpHeaderAuth"),
                       http("Two", authentication="genericCredentialType", genericAuthType="httpQueryAuth")))
    first, second = compiled(bundle).steps
    (a, b) = bundle.report.required_secrets
    assert first.input["headers"]["Authorization"] == a.reference and a.reference.startswith("secret:import-")
    assert second.input["query"]["api_key"] == b.reference != a.reference
    assert a.used_by == (first.id,) and a.hint == "httpHeaderAuth api.example.com"
    assert bundle.report.outcome == "needs_setup"


def test_an_oauth_credential_and_binary_data_are_open_items():
    bundle = run(chain(start(),
                       http(authentication="predefinedCredentialType", nodeCredentialType="googleDriveOAuth2Api"),
                       http("Upload", method="POST", sendBody=True, contentType="multipart-form-data")))
    assert codes(bundle) == ["mcp_tool_as_a_step", "http_binary_or_multipart"]
    assert bundle.report.outcome == "rejected" or bundle.report.outcome == "partial"


def test_if_becomes_a_branch_with_both_arms():
    check = node("Check", "if", {"conditions": {"combinator": "and", "conditions": [
        {"leftValue": "={{ $json.count }}", "rightValue": 3, "operator": {"type": "number", "operation": "gt"}},
        {"leftValue": "={{ $json.state }}", "rightValue": "done", "operator": {"type": "string", "operation": "notEquals"}},
    ]}})
    bundle = run(n8n([start(), http(), check, http("Yes"), http("No")],
                     [("Start", "Get"), ("Get", "Check"), ("Check", 0, "Yes"), ("Check", 1, "No")]))
    spec = compiled(bundle)
    branch = only(spec, BranchStep)
    get = spec.steps[0]
    assert branch.cases[0].when.all[0].op == "gt"
    assert branch.cases[0].when.all[0].left == {"$ref": f"steps.{get.id}.output.json.count"}
    assert branch.cases[0].when.all[1].not_.op == "eq"
    by_id = {s.id: s for s in spec.steps}
    assert by_id[branch.cases[0].next].input["url"] == "https://api.example.com/items"
    assert branch.default != branch.cases[0].next and by_id[branch.default].type == "tool"
    assert bundle.report.open_items == ()


def test_a_condition_without_an_equivalent_is_an_open_item():
    check = node("Check", "if", {"conditions": {"string": [
        {"value1": "={{ $json.name }}", "operation": "startsWith", "value2": "a"}]}})
    bundle = run(n8n([start(), http(), check, http("Yes")], [("Start", "Get"), ("Get", "Check"), ("Check", 0, "Yes")]))
    assert "condition_operator" in codes(bundle) and TODO_TOOL_ID in tools(compiled(bundle))


def test_switch_becomes_one_case_per_rule():
    switch = node("Route", "switch", {"rules": {"values": [
        {"conditions": {"conditions": [{"leftValue": "={{ $json.kind }}", "rightValue": v,
                                        "operator": {"type": "string", "operation": "equals"}}]}}
        for v in ("a", "b")]}, "options": {"fallbackOutput": "extra"}})
    bundle = run(n8n([start(), http(), switch, http("A"), http("B"), http("C")], [
        ("Start", "Get"), ("Get", "Route"), ("Route", 0, "A"), ("Route", 1, "B"), ("Route", 2, "C")]))
    branch = only(compiled(bundle), BranchStep)
    assert [c.when.right for c in branch.cases] == ["a", "b"] and branch.default not in {c.next for c in branch.cases}


def test_a_filter_and_the_list_nodes_become_json_query():
    bundle = run(chain(
        start(), http(),
        node("Keep", "filter", {"conditions": {"conditions": [{"leftValue": "={{ $json.score }}", "rightValue": 5,
                                                               "operator": {"type": "number", "operation": "gt"}}]}}),
        node("Order", "sort", {"sortFieldsUi": {"sortField": [{"fieldName": "score", "order": "descending"}]}}),
        node("Top", "limit", {"maxItems": 3}),
        node("Names", "aggregate", {"fieldsToAggregate": {"fieldToAggregate": [{"fieldToAggregate": "name"}]}}),
    ))
    spec = compiled(bundle)
    expressions = [s.input["expression"] for s in spec.steps if s.type == "tool" and s.tool_id == "json.query"]
    assert expressions == ["[?score > `5`]", "reverse(sort_by(@, &score))", "[:3]", "{name: [].name}"]
    assert spec.steps[2].input["data"] == {"$ref": f"steps.{spec.steps[1].id}.output.result"}


def test_set_is_folded_into_the_step_that_reads_it():
    bundle = run(chain(
        start(), http(),
        node("Shape", "set", {"assignments": {"assignments": [
            {"name": "greeting", "value": "hello"}, {"name": "who", "value": "={{ $json.name }}"}]}}),
        http("Send", method="POST", sendBody=True, specifyBody="keypair",
             bodyParameters={"parameters": [{"name": "text", "value": "={{ $json.greeting }}"},
                                            {"name": "to", "value": "={{ $json.who }}"}]}),
    ))
    spec = compiled(bundle)
    assert len(spec.steps) == 2
    assert spec.steps[1].input["json"] == {"text": "hello", "to": {"$ref": f"steps.{spec.steps[0].id}.output.json.name"}}


def test_a_batch_loop_becomes_foreach_with_its_bound_stated():
    bundle = run(n8n(
        [start(), http(), node("Batch", "splitInBatches"), http("One", "=https://api.example.com/{{ $json.id }}"),
         http("After")],
        [("Start", "Get"), ("Get", "Batch"), ("Batch", 0, "After"), ("Batch", 1, "One"), ("One", "Batch")]))
    spec = compiled(bundle)
    loop = only(spec, ForeachStep)
    assert loop.max_items == 100 and loop.items == {"$ref": f"steps.{spec.steps[0].id}.output.json"}
    assert "{{ loop." + loop.id + ".item.id }}" in loop.body.steps[0].input["url"]["$template"]
    assert "per_item_bound" in warned(bundle) and spec.steps[-1].input["url"] == "https://api.example.com/items"


def test_split_out_runs_the_following_actions_once_per_item():
    bundle = run(chain(start(), http(), node("Split", "splitOut", {"fieldToSplitOut": "rows"}),
                       http("Each", "=https://api.example.com/{{ $json.id }}")))
    loop = only(compiled(bundle), ForeachStep)
    assert loop.items["$ref"].endswith(".output.json.rows") and len(loop.body.steps) == 1
    assert "per_item_bound" in warned(bundle)


def test_waits_become_sleep_or_a_human_wait():
    bundle = run(chain(start(), node("Nap", "wait", {"amount": 5, "unit": "minutes"})))
    assert only(compiled(bundle), SleepStep).duration == 300
    human = run(chain(start(), node("Ask", "wait", {"resume": "form", "formFields": {"values": [
        {"fieldLabel": "reason"}]}})))
    ask = only(compiled(human), InputStep)
    assert ask.resume_schema["properties"] == {"reason": {"type": "string"}} and "wait_timeout_assumed" in warned(human)
    callback = run(chain(start(), node("Hook", "wait", {"resume": "webhook"})))
    assert codes(callback) == ["wait_for_callback"]


def test_execute_workflow_needs_the_child_imported_first():
    bundle = run(chain(start(), node("Child", "executeWorkflow", {"workflowId": "123"})))
    assert codes(bundle) == ["unmapped_node"] and "child_workflow_must_be_imported" in warned(bundle)


def test_stop_and_error_returns_an_error():
    spec = compiled(run(chain(start(), node("Stop", "stopAndError", {"errorMessage": "no stock"}))))
    assert spec.steps[0].tool_id == "workflow.return"
    assert spec.steps[0].input["value"] == {"error": {"code": "imported_stop", "message": "no stock"}}


def test_rss_reads_through_the_feed_reducer():
    spec = compiled(run(chain(start(), node("Feed", "rssFeedRead", {"url": "https://news.example.com/rss"}))))
    assert spec.steps[0].tool_id == "http.request" and spec.steps[0].input["parse_feed"] == {"max_items": 20}


def agent_flow(kind="agent", **params):
    return n8n(
        [start(), node("Brain", AI + kind, params),
         node("Model", AI + "lmChatOpenAi", {"model": "some-model-9"}), node("Memory", AI + "memoryBufferWindow"),
         node("Web", AI + "toolHttpRequest", {"url": "https://api.example.com"}),
         node("Parser", AI + "outputParserStructured", {"jsonSchemaExample": '{"answer": "x"}'}),
         node("Mail", "gmailTool"), node("Docs", AI + "vectorStoreQdrant", {"mode": "retrieve-as-tool"})],
        [("Start", "Brain"), ("Model", "ai_languageModel", 0, "Brain"), ("Memory", "ai_memory", 0, "Brain"),
         ("Web", "ai_tool", 0, "Brain"), ("Parser", "ai_outputParser", 0, "Brain"), ("Mail", "ai_tool", 0, "Brain"),
         ("Docs", "ai_tool", 0, "Brain")])


def test_an_agent_with_its_sub_nodes_becomes_one_agent_and_a_step():
    bundle = run(agent_flow(promptType="define", text="=Answer: {{ $json.question }}",
                            options={"systemMessage": "You are careful."}))
    (agent,) = bundle.agents
    assert agent.instructions == "You are careful." and agent.model is None and agent.memory is True
    assert agent.tools == ("http.request",)
    assert agent.output_schema == {"type": "object", "properties": {"answer": {"type": "string"}},
                                   "required": ["answer"], "additionalProperties": False}
    step = only(compiled(bundle), AgentStep)
    assert step.input["prompt"] == {"$template": "Answer: {{ input.question }}"}
    assert compiled(bundle).input_schema["properties"] == {"question": {}}
    assert {(c.kind, c.service) for c in bundle.report.required_connections} == {
        ("mcp_server", "gmailTool"), ("knowledge_base", "vectorStoreQdrant")}
    assert [w.detail for w in bundle.report.warnings if w.code == "model_replaced"] == ["some-model-9"]
    assert bundle.report.review == (agent.id,)


@pytest.mark.parametrize("kind, params, schema_key", [
    ("textClassifier", {"inputText": "={{ $json.t }}", "categories": {"categories": [
        {"category": "billing"}, {"category": "bug"}]}}, "category"),
    ("informationExtractor", {"text": "={{ $json.t }}", "attributes": {"attributes": [
        {"name": "city", "description": "where"}]}}, "city"),
    ("chainLlm", {"promptType": "define", "text": "Say hi"}, None),
    ("chainSummarization", {}, None),
])
def test_the_other_model_nodes_become_agents_too(kind, params, schema_key):
    bundle = run(chain(start(), node("Think", AI + kind, params)))
    (agent,) = bundle.agents
    assert only(compiled(bundle), AgentStep)
    assert (schema_key is None) == (agent.output_schema is None)
    if schema_key:
        assert schema_key in agent.output_schema["properties"]


def test_the_openai_text_node_is_an_agent_and_its_images_are_not():
    text = run(chain(start(), node("Gpt", AI + "openAi", {"messages": {"values": [{"content": "Hello"}]}})))
    assert len(text.agents) == 1
    image = run(chain(start(), node("Draw", AI + "openAi", {"resource": "image", "prompt": "a cat"})))
    assert codes(image) == ["media_generation"] and image.agents == ()


def test_vector_retrieval_outside_an_agent_is_a_knowledge_requirement():
    bundle = run(chain(start(), node("Find", AI + "vectorStorePinecone", {"mode": "load"})))
    assert codes(bundle) == ["retrieval_as_a_step"]
    assert [c.kind for c in bundle.report.required_connections] == ["knowledge_base"]


@pytest.mark.parametrize("kind, params, extra, code, connection", [
    ("slack", {}, {"credentials": {"slackApi": {"id": "1", "name": "x"}}}, "service_adapter", None),
    ("gmail", {}, {"credentials": {"gmailOAuth2": {"id": "1", "name": "x"}}}, "mcp_tool_as_a_step", "connected_account"),
    ("postgres", {}, {}, "mcp_tool_as_a_step", "mcp_server"),
    ("code", {"jsCode": "return items"}, {}, "code_node", None),
    ("function", {}, {}, "code_node", None),
    ("executeCommand", {}, {}, "host_access", None),
    ("extractFromFile", {}, {}, "binary_files", None),
    ("html", {"operation": "extractHtmlContent"}, {}, "css_selector_extraction", None),
    ("markdown", {}, {}, "data_transform_missing", None),
    ("respondToWebhook", {}, {}, "webhook_response", None),
    ("n8n-nodes-community.thing", {}, {}, "unmapped_node", None),
])
def test_what_has_no_equivalent_is_an_open_item_naming_its_type(kind, params, extra, code, connection):
    bundle = run(chain(start(), node("It", kind, params, **extra)))
    (item,) = bundle.report.open_items
    assert item.code == code and item.source_node_type.endswith(kind.split(".")[-1])
    assert [c.kind for c in bundle.report.required_connections] == ([connection] if connection else [])
    step = compiled(bundle).steps[0]
    assert step.tool_id == TODO_TOOL_ID and step.input["reason"] == code and step.id == item.step_id


def test_schedule_and_webhook_triggers_are_suggested_never_made():
    bundle = run(chain(node("Daily", "scheduleTrigger", {"rule": {"interval": [
        {"field": "cronExpression", "expression": "0 8 * * 1"}]}}), http()))
    assert any("0 8 * * 1" in line for line in bundle.suggested)
    hook = run(chain(node("In", "webhook", {"path": "CANARY-path"}), http("Use", "=https://api.example.com/{{ $json.body.id }}")))
    spec = compiled(hook)
    assert spec.input_schema["properties"] == {"id": {}} and any("webhook" in line.lower() for line in hook.suggested)
    assert "CANARY-path" not in hook.model_dump_json()


def test_an_app_trigger_is_an_open_item():
    bundle = run(chain(node("Mail", "gmailTrigger"), http()))
    assert codes(bundle) == ["app_event_trigger"]


def test_two_triggers_make_two_workflows():
    bundle = run(n8n([start(), node("Cron", "scheduleTrigger"), http(), http("Other")],
                     [("Start", "Get"), ("Cron", "Other")]))
    assert len(bundle.workflows) == 2 and "several_triggers" in warned(bundle)
    assert bundle.report.outcome == "partial"


def test_a_javascript_expression_is_never_translated():
    bundle = run(chain(start(), http(), http("B", "=https://api.example.com/{{ $json.name.toUpperCase() }}")))
    assert "js_expression" in codes(bundle)
    assert "toUpperCase" not in bundle.model_dump_json()
    runtime = run(chain(start(), http("B", "={{ $env.HOST }}")))
    assert "runtime_variable" in codes(runtime)


def test_a_reference_that_not_every_path_runs_is_replaced():
    check = node("Check", "if", {"conditions": {"conditions": [
        {"leftValue": "={{ $json.ok }}", "rightValue": True, "operator": {"type": "boolean", "operation": "true"}}]}})
    bundle = run(n8n(
        [start(), http(), check, http("Yes"), http("Join", "={{ $node[\"Yes\"].json.url }}")],
        [("Start", "Get"), ("Get", "Check"), ("Check", 0, "Yes"), ("Check", 1, "Join"), ("Yes", "Join")]))
    assert "unreadable_reference" in codes(bundle)


def test_a_fan_out_runs_one_after_another_and_says_so():
    bundle = run(n8n([start(), http(), http("A"), http("B")], [("Start", "Get"), ("Get", "A"), ("Get", "B")]))
    spec = compiled(bundle)
    assert len(spec.steps) == 3 and "fan_out_serialised" in warned(bundle)


def test_a_cycle_without_a_loop_node_is_an_open_item():
    bundle = run(n8n([start(), http(), http("Again")], [("Start", "Get"), ("Get", "Again"), ("Again", "Get")]))
    assert "unmapped_node" in codes(bundle) or "cycle_removed" in warned(bundle)


def test_disabled_notes_and_no_op_nodes_leave_no_step():
    spec = compiled(run(chain(start(), node("Note", "stickyNote", {"content": "x"}), node("Skip", "noOp"),
                              {**http("Off"), "disabled": True}, http("On"))))
    assert len(spec.steps) == 1


def test_more_steps_than_a_workflow_holds_are_cut_and_reported():
    bundle = run(chain(start(), *[http(f"H{i}") for i in range(70)]))
    assert "too_many_steps" in warned(bundle) and bundle.report.outcome == "partial"


def test_a_tool_the_tenant_does_not_offer_is_an_open_item():
    from workflow_import_tests.builders import ALLOWLIST

    none = ALLOWLIST.model_copy(update={"tools": ()})
    bundle = run(chain(start(), http()), allowlist=none)
    assert codes(bundle) == ["unmapped_node"] and "tool_not_offered" in warned(bundle)


def test_step_ids_come_from_the_type_never_from_node_names():
    bundle = run(chain(start(), http("Alex Example's private call"), node("Secret plan", "code")))
    ids = [s.id for s in compiled(bundle).steps]
    assert ids == ["request_1", "todo_1"] and "Alex" not in bundle.model_dump_json()


def test_every_open_item_code_is_one_the_format_knows():
    from eap_schemas.architect import TODO_REASONS
    from eap_workflow_import import dify as dify_module
    from eap_workflow_import import n8n as n8n_module

    used = {*n8n_module.OPEN_ITEMS.values(), *n8n_module.TRIGGER_OPEN.values(), *dify_module.OPEN_ITEMS.values()}
    assert used - set(TODO_REASONS) == set()
    assert codes(run(chain(start(), node("File", "readWriteFile")))) == ["host_access"]


@pytest.mark.parametrize("links", [
    # a retry arm back to the wait, directly and after a step
    [("Start", "Pause"), ("Pause", "Poll"), ("Poll", "Done"), ("Done", 0, "After"), ("Done", 1, "Pause")],
    [("Start", "Pause"), ("Pause", "Poll"), ("Poll", "Done"), ("Done", 0, "After"), ("Done", 1, "Again"),
     ("Again", "Pause")],
], ids=["direct", "through-a-step"])
def test_a_cycle_through_a_branch_is_cut_not_kept(links):
    done = node("Done", "if", {"conditions": {"combinator": "and", "conditions": [
        {"leftValue": "={{ $json.state }}", "rightValue": "ok", "operator": {"type": "string", "operation": "equals"}}]}})
    nodes = [start(), node("Pause", "wait", {"amount": 1, "unit": "minutes"}), http("Poll"), done, http("After"),
             http("Again")]
    bundle = run(n8n(nodes, links))
    assert "cycle_removed" in warned(bundle) and "conversion_fallback" not in warned(bundle)
    assert only(compiled(bundle), BranchStep)


def test_the_node_before_is_the_one_in_the_same_flow():
    # two triggers feed one request: each workflow reads its own trigger
    ask = http("Ask", url="=https://api.example.com/{{ $json.id }}")
    bundle = run(n8n([start(), node("Hook", "webhook", {"path": "p"}), node("Wrap", "noOp"), ask],
                     [("Start", "Ask"), ("Hook", "Wrap"), ("Wrap", "Ask")]))
    assert codes(bundle) == [] and len(bundle.workflows) == 2


def test_a_batch_loop_reads_what_came_before_it_not_its_own_back_edge():
    nodes = [start(), http("List"), node("Batches", "splitInBatches"), http("Each"), http("After")]
    links = [("Each", "Batches"), ("Start", "List"), ("List", "Batches"), ("Batches", 0, "After"),
             ("Batches", 1, "Each")]
    bundle = run(n8n(nodes, links))
    assert codes(bundle) == [] and only(compiled(bundle), ForeachStep)


def test_a_loop_over_a_list_that_not_every_path_made_is_open():
    check = node("Check", "if", {"conditions": {"combinator": "and", "conditions": [
        {"leftValue": "={{ $json.a }}", "rightValue": 1, "operator": {"type": "number", "operation": "equals"}}]}})
    nodes = [start(), check, http("Left"), http("Right"), node("Split", "splitOut", {"fieldToSplitOut": "rows"}),
             http("Each")]
    links = [("Start", "Check"), ("Check", 0, "Left"), ("Check", 1, "Right"), ("Left", "Split"), ("Right", "Split"),
             ("Split", "Each")]
    bundle = run(n8n(nodes, links))
    assert "conversion_fallback" not in warned(bundle) and "unreadable_reference" in codes(bundle)
    assert only(compiled(bundle), BranchStep)


def test_a_file_is_rejected_only_when_no_node_maps():
    nothing = run(n8n([node("Run", "code")], []))
    assert nothing.report.outcome == "rejected"
    assert run(chain(start(), node("Run", "code"))).report.outcome == "partial"
    assert run(chain(node("Skip", "noOp"), node("Run", "code"))).report.outcome == "rejected"


def test_a_webhook_start_says_the_sender_must_sign():
    bundle = run(chain(node("Hook", "webhook", {"path": "p"}), http()))
    assert "unsigned_webhook" in warned(bundle) and bundle.report.outcome == "partial"


def test_two_splits_sharing_what_follows_do_not_repeat_a_step():
    nodes = [start(), http("List"), node("One", "splitOut", {"fieldToSplitOut": "a"}),
             node("Two", "splitOut", {"fieldToSplitOut": "b"}), http("Each")]
    links = [("Start", "List"), ("List", "One"), ("List", "Two"), ("One", "Each"), ("Two", "Each")]
    bundle = run(n8n(nodes, links))
    assert "conversion_fallback" not in warned(bundle)


@pytest.mark.parametrize("output", ["Notes", {"a": 1}, None, 99])
def test_an_odd_switch_rule_does_not_break_the_conversion(output):
    rules = {"rules": [{"operation": "equal", "value2": "x", "output": output}]}
    route = node("Route", "switch", {"value1": "={{ $json.kind }}", "rules": rules})
    run(n8n([start(), route, http("A")], [("Start", "Route"), ("Route", 0, "A")]))
