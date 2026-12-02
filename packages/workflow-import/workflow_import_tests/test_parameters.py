"""The parameters kept for the nodes that stay open: no credential, address, webhook path or pinned value among them."""

from __future__ import annotations

import json

from eap_workflow_import import convert_with_findings
from eap_workflow_import.parameters import MAX_ITEM_BYTES, safe_parameters

from .builders import ALLOWLIST, chain, node, start

CANARIES = (
    "sk-FAKEFAKEFAKEFAKEFAKE0001", "fake-header-value-7731", "someone@mail.test", "stored-secret-name",
    "hook-path-5521", "FAKEopaque0123456789abcdefXYZ", "fake-url-token-9912", "fake-password-3310",
    "fake-credential-name",
)


def test_an_open_node_keeps_its_parameters_without_credentials_or_addresses():
    content = chain(start(), node("Send", "n8n-nodes-base.acme", {
        "operation": "create", "channel": "#reports", "to": "someone@mail.test", "webhookId": "hook-path-5521",
        "path": "hook-path-5521", "apiKey": "fake-password-3310",
        "note": "use sk-FAKEFAKEFAKEFAKEFAKE0001 and secret:stored-secret-name",
        "headers": [{"name": "Authorization", "value": "fake-header-value-7731"}],
        "text": "password: fake-password-3310\nid FAKEopaque0123456789abcdefXYZ",
        "url": "https://user:fake-password-3310@api.example.com/v1?token=fake-url-token-9912",
    }, credentials={"acmeApi": {"id": "1", "name": "fake-credential-name"}}))
    bundle, found = convert_with_findings(content, allowlist=ALLOWLIST)
    (item,) = bundle.report.open_items
    kept = found.open_parameters[item.step_id]
    assert kept["operation"] == "create" and kept["channel"] == "#reports"
    assert kept["apiKey"] == "[removed]" and kept["headers"][0]["value"] == "[removed]"
    assert kept["url"].startswith("https://api.example.com/v1")
    wire = json.dumps(found.open_parameters) + bundle.model_dump_json() + repr(found)
    assert not [c for c in CANARIES if c in wire]


def test_a_converted_node_keeps_nothing():
    content = chain(start(), node("Get", "n8n-nodes-base.httpRequest", {"url": "https://api.example.com/x"}))
    _bundle, found = convert_with_findings(content, allowlist=ALLOWLIST)
    assert found.open_parameters == {}


def test_an_item_is_bounded_and_stays_data():
    kept = safe_parameters({"a": "x " * 4000, "b": "y " * 4000, "c": "d " * 4000, "d": "{{ input.q }}", "$ref": "input.q",
                            "deep": [[[[[[[[[[[["z"]]]]]]]]]]]]})
    text = json.dumps(kept)
    assert len(text.encode()) <= MAX_ITEM_BYTES and "{{" not in text and '"$ref"' not in text


def test_the_same_file_gives_the_same_parameters():
    content = chain(start(), node("Code", "n8n-nodes-base.code", {"jsCode": "return 1"}))
    first, second = (convert_with_findings(content, allowlist=ALLOWLIST)[1].open_parameters for _ in range(2))
    assert first == second and list(first.values()) == [{"jsCode": "return 1"}]
