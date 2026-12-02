"""What a person confirms before an import: the literal secrets the file held (found, never put in the bundle) and the
e-mail addresses, which become workflow inputs. The values leave the converter only in `Findings`."""

from __future__ import annotations

import json
import re

import pytest

from eap_workflow_import import convert_with_findings

from .builders import ALLOWLIST, chain, check, dify, dnode, node, start

KEY = "CANARY-secret-value-9931"
ADDRESS = "canary.person@canary-mail.test"


def found(content: bytes, **choices):
    bundle, findings = convert_with_findings(content, allowlist=ALLOWLIST, file_name="flow.json", **choices)
    check(bundle)
    return bundle, findings


def http(name: str = "Get", **parameters):
    return node(name, "httpRequest", {"url": "https://api.example.com/items", **parameters})


def with_header(value: str = KEY, header: str = "X-Api-Key", name: str = "Get"):
    return http(name, sendHeaders=True, headerParameters={"parameters": [{"name": header, "value": value}]})


def test_a_literal_secret_is_found_with_its_place_and_left_out_of_the_bundle():
    bundle, findings = found(chain(start(), with_header()))
    (secret,) = findings.secrets
    (required,) = bundle.report.required_secrets
    assert secret.key == required.reference and secret.value == KEY
    assert secret.node == "Get" and secret.field == "header X-Api-Key"
    assert secret.suggested_name == "get_x_api_key"
    assert KEY not in bundle.model_dump_json() and KEY not in repr(findings)
    assert bundle.report.bound_secrets == ()


def test_the_scheme_stays_in_the_draft_and_only_the_key_is_found():
    bundle, findings = found(chain(start(), with_header(f"Bearer {KEY}", "Authorization")))
    (secret,) = findings.secrets
    assert secret.value == KEY
    assert bundle.workflows[0].steps[0].params["headers"]["Authorization"] == f"Bearer {secret.key}"


def test_secrets_in_the_query_and_a_json_body_are_found_unchanged():
    long_key = "sk-" + "Z9" * 20
    content = chain(start(), node("Send", "httpRequest", {
        "method": "POST", "url": f"https://api.example.com/x?api_key={KEY}&page=1", "sendBody": True,
        "specifyBody": "json", "jsonBody": json.dumps({"password": long_key, "other": "ok"})}))
    bundle, findings = found(content)
    assert {(s.field, s.value) for s in findings.secrets} == {("query api_key", KEY), ("body password", long_key)}
    text = bundle.model_dump_json()
    assert KEY not in text and long_key not in text


def test_a_dify_api_key_and_header_line_are_found():
    content = dify([
        dnode("s", "start"),
        dnode("h", "http-request", url="https://api.example.com/x", method="get", headers=f"X-Token:{KEY}",
              authorization={"type": "api-key", "config": {"type": "bearer", "api_key": "CANARY-auth-7720"}}),
    ], [("s", "h")])
    bundle, findings = found(content)
    assert {s.value for s in findings.secrets} == {KEY, "CANARY-auth-7720"}
    text = bundle.model_dump_json()
    assert KEY not in text and "CANARY-auth-7720" not in text


def test_authentication_without_a_value_in_the_file_offers_nothing_to_store():
    content = chain(start(), http(authentication="genericCredentialType", genericAuthType="httpHeaderAuth"))
    bundle, findings = found(content)
    assert bundle.report.required_secrets and findings.secrets == ()


def test_a_reference_the_file_wrote_is_not_a_value_to_store():
    bundle, findings = found(chain(start(), with_header("secret:crm-api-token")))
    assert findings.secrets == () and "crm-api-token" not in bundle.model_dump_json()


def test_two_places_with_one_value_get_one_suggested_name_and_different_values_do_not():
    _, findings = found(chain(start(), with_header(name="Get"), with_header(name="Again"),
                              with_header("CANARY-other-1182", name="Get more")))
    first, second, third = findings.secrets
    assert first.suggested_name == second.suggested_name != third.suggested_name


def test_a_suggested_name_never_holds_the_value():
    _, findings = found(chain(start(), with_header("canarytoken123456", name="canarytoken123456")))
    (secret,) = findings.secrets
    assert "canarytoken" not in secret.suggested_name and "canarytoken" not in secret.node
    assert re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", secret.suggested_name)


def test_a_chosen_name_replaces_the_placeholder_and_the_others_stay():
    content = chain(start(), with_header(name="One"), with_header("CANARY-other-1182", name="Two"))
    _, findings = found(content)
    one, two = findings.secrets
    bundle, _ = found(content, secret_names={one.key: "crm.key"})
    steps = bundle.workflows[0].steps
    assert steps[0].params["headers"]["X-Api-Key"] == "secret:crm.key"
    assert steps[1].params["headers"]["X-Api-Key"] == two.key
    assert [r.reference for r in bundle.report.required_secrets] == [two.key]
    (bound,) = bundle.report.bound_secrets
    assert bound.reference == "secret:crm.key" and bound.used_by == (steps[0].id,)


# ------------------------------------------------------------------------------------------------ e-mail addresses


def mail(parameters: dict, name: str = "Mail"):
    return node(name, "emailSend", parameters)


def post(body: dict, name: str = "Post"):
    return node(name, "httpRequest", {
        "method": "POST", "url": "https://api.example.com/notify", "sendBody": True, "specifyBody": "json",
        "jsonBody": json.dumps(body)})


def test_an_address_becomes_a_required_input_the_step_reads():
    bundle, findings = found(chain(start(), post({"notifyTo": ADDRESS, "text": "hi"})))
    (spec,) = bundle.workflows
    (email,) = findings.emails
    assert email.input == "notify_to" and email.address == ADDRESS and email.field == "notifyTo"
    assert spec.steps[0].params["json"]["notifyTo"] == {"$ref": "input.notify_to"}
    schema = spec.input_schema
    assert schema["properties"]["notify_to"]["type"] == "string" and "notify_to" in schema["required"]
    assert "default" not in schema["properties"]["notify_to"]
    (listed,) = bundle.report.email_inputs
    assert (listed.input, listed.step_id) == ("notify_to", spec.steps[0].id)
    assert ADDRESS not in bundle.model_dump_json()


def test_an_address_inside_text_becomes_a_template():
    bundle, _ = found(chain(start(), post({"message": f"Write to {ADDRESS} today"})))
    assert bundle.workflows[0].steps[0].params["json"]["message"] == {
        "$template": "Write to {{ input.message }} today"}


def test_a_chosen_default_is_in_the_input_schema_only_and_is_applied():
    content = chain(start(), post({"notify_to": ADDRESS}))
    _, findings = found(content)
    bundle, _ = found(content, email_defaults=(findings.emails[0].key,))
    schema = bundle.workflows[0].input_schema
    assert schema["properties"]["notify_to"]["default"] == ADDRESS
    assert schema["properties"]["notify_to"]["x-eap-apply-default"] is True
    assert "notify_to" not in schema.get("required", ())
    assert ADDRESS not in bundle.report.model_dump_json()
    assert bundle.model_dump_json().count(ADDRESS) == 1


def test_one_address_is_one_input_and_two_addresses_in_one_field_name_are_two():
    other = "second.canary@canary-mail.test"
    bundle, findings = found(chain(
        start(), post({"to": ADDRESS}, "A"), post({"to": ADDRESS}, "B"), post({"to": other}, "C")))
    assert [e.input for e in findings.emails] == ["to", "to_2"]
    steps = bundle.workflows[0].steps
    assert steps[0].params["json"]["to"] == steps[1].params["json"]["to"] == {"$ref": "input.to"}
    assert steps[2].params["json"]["to"] == {"$ref": "input.to_2"}
    assert other not in bundle.model_dump_json()


def test_an_address_in_a_node_that_stays_open_is_an_input_nothing_requires():
    bundle, findings = found(chain(start(), mail({"toEmail": ADDRESS, "subject": "s"})))
    (email,) = findings.emails
    assert email.input == "to_email"
    (spec,) = bundle.workflows
    assert "to_email" in spec.input_schema["properties"] and "to_email" not in spec.input_schema.get("required", ())
    assert ADDRESS not in bundle.model_dump_json()


def test_an_address_in_instructions_stays_removed_but_is_listed():
    content = chain(start(), node("Think", "@n8n/n8n-nodes-langchain.agent", {
        "promptType": "define", "text": "Go", "options": {"systemMessage": f"Report to {ADDRESS}."}}))
    bundle, findings = found(content)
    assert bundle.agents[0].instructions == "Report to [email removed]."
    assert [e.input for e in findings.emails] == ["system_message"]
    assert ADDRESS not in bundle.model_dump_json()


def test_an_address_set_by_one_node_and_read_by_another_keeps_its_input():
    content = chain(start(), node("Set", "set", {"assignments": {"assignments": [
        {"name": "owner", "value": ADDRESS, "type": "string"}]}}), post_expression())
    bundle, _ = found(content)
    assert ADDRESS not in bundle.model_dump_json()
    body = bundle.workflows[0].steps[0].params["json"]
    assert body["a"] == {"$ref": "input.owner"}
    assert body["b"] == {"$template": "to {{ input.owner }}"}


def post_expression():
    return node("Post", "httpRequest", {
        "method": "POST", "url": "https://api.example.com/n", "sendBody": True, "bodyParameters": {"parameters": [
            {"name": "a", "value": "={{ $json.owner }}"}, {"name": "b", "value": "=to {{ $json.owner }}"}]}})


def test_an_address_in_a_condition_a_query_and_a_return_value_is_replaced():
    content = chain(start(), node("Get", "httpRequest", {
        "url": f"https://api.example.com/x?recipient={ADDRESS.replace('@', '%40')}"}), node(
        "Done", "set", {"assignments": {"assignments": [{"name": "reply", "value": ADDRESS}]}}))
    bundle, _ = found(content)
    text = bundle.model_dump_json()
    assert "canary" not in text.lower()
    assert "{{ input." in text or '"$ref": "input.' in text or '"$ref":"input.' in text


def test_a_secret_is_never_taken_for_an_address():
    value = "user@canary-mail.test:CANARY-pw"
    content = chain(start(), with_header(value, "X-Password"), http(
        "Other", url="https://admin:CANARYpw@canary-db.test/x"))
    bundle, findings = found(content)
    assert findings.emails == () and "CANARY" not in bundle.model_dump_json()


def test_a_dify_address_becomes_an_input_too():
    content = dify([
        dnode("s", "start"),
        dnode("h", "http-request", url="https://api.example.com/x", method="post",
              body={"type": "json", "data": [{"value": json.dumps({"reply_to": ADDRESS})}]}),
    ], [("s", "h")])
    bundle, findings = found(content)
    assert [e.input for e in findings.emails] == ["reply_to"] and ADDRESS not in bundle.model_dump_json()
    assert bundle.workflows[0].steps[0].params["json"]["reply_to"] == {"$ref": "input.reply_to"}


def test_an_input_name_the_workflow_already_has_gets_a_number():
    content = dify([
        dnode("s", "start", variables=[{"variable": "reply_to", "type": "text-input"}]),
        dnode("h", "http-request", url="https://api.example.com/x", method="post",
              body={"type": "json", "data": json.dumps({"reply_to": ADDRESS})}),
    ], [("s", "h")])
    bundle, findings = found(content)
    assert [e.input for e in findings.emails] == ["reply_to_2"]
    assert list(bundle.workflows[0].input_schema["properties"]) == ["reply_to", "reply_to_2"]


def test_the_same_file_finds_the_same_things():
    content = chain(start(), with_header(), post({"to": ADDRESS}))
    assert found(content) == found(content)


@pytest.mark.parametrize("marker", ["", ""])
def test_a_file_cannot_write_its_own_input_marker(marker):
    bundle, findings = found(chain(start(), post({"a": f"{marker}x:1{marker}"})))
    assert findings.emails == () and "input." not in json.dumps(bundle.workflows[0].steps[0].params)


def test_a_field_name_the_person_is_shown_is_cleaned_like_other_file_text():
    _, findings = found(chain(start(), mail({"to\ud800Email": ADDRESS})))
    (email,) = findings.emails
    email.field.encode("utf-8")
    assert email.field == "toEmail" and email.input == "to_email"
