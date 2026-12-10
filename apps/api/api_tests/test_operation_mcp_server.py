"""`mcp_server.connect` and `mcp_server.install` (tier 3) as operation cards: what the card says about the host, the image and
the variables, what the person picks and types, and that no credential is ever anywhere but sealed with the server."""

from __future__ import annotations

import logging
import uuid

import pytest
from eap_db.testing import delete_tenant_rows

from eap_api.services.access import Access
from eap_api.services.errors import Forbidden
from eap_api.services.mcp_servers import McpServerService
from eap_api.services.operations.registry import OPERATIONS

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .mcp_runtime_helpers import make_entry
from .operation_probes import allow
from .run_helpers import requires_pg
from .test_agent_workflows import ALICE, cleanup  # noqa: F401 - fixtures
from .test_operation_approval import audit, decision_event, open_card, person, proposal
from .test_operations_assess import bot, clean_proposals, ok  # noqa: F401 - fixtures

pytestmark = requires_pg

# Recognisable fake values: each must be in no card, answer, row or log (the scan at the end of a test), except sealed.
FAKE_VALUE = "fake-mcp-secret-marker-7d41e9"
FAKE_STORED = "fake-stored-secret-marker-02ac55"
URL = "https://mcp.example.com/mcp"


@pytest.fixture(autouse=True)
def _clean(world):  # noqa: F811
    yield
    with world.app.state.database_engine.begin() as conn:
        for tenant in world.tenants:
            delete_tenant_rows(conn, tenant, "mcp_servers", "tenant_secrets", "audit_log")


def store(bot, name: str, value: str = FAKE_STORED) -> None:
    with bot.world.rest() as c:
        assert c.put(f"/secrets/{name}", json={"value": value}, headers=bot.headers).status_code == 200


def servers(bot) -> list[dict]:
    with bot.world.rest() as c:
        r = c.get("/mcp-servers", headers=bot.headers)
    assert r.status_code == 200, r.text
    return r.json()


def assess(bot, operation: str, args: dict) -> dict:
    allow(bot, "mcp_server.connect", "mcp_server.install")
    return ok(bot, "assess", {"operation": operation, "args": args, "why": "x"}, call=uuid.uuid4().hex)


def card_for(bot, operation: str, args: dict):
    allow(bot, "mcp_server.connect", "mcp_server.install")
    return open_card(bot, operation, args)


def approve(bot, call: str, card_hash: str, inputs: dict, headers=None):
    with bot.world.rest() as c:
        return c.post(f"/runs/{bot.run_id}/tool-approvals/{call}/approve",
                      json={"card_hash": card_hash, "inputs": inputs}, headers=headers or bot.headers)


def seed(bot, **over):
    entry = make_entry(**over)
    bot.world.seed(entry)
    return entry


def scan(bot, marker: str, *, sealed: bool = False) -> None:
    """`marker` is in no row an operation wrote (a sealed row holds it only as ciphertext, never as text)."""
    tables = ["operation_proposals", "audit_log", "execution_events", "mcp_servers", "mcp_runtimes"]
    for table in tables:
        rows = bot.world.sql(f"SELECT CAST(t AS text) FROM {table} t WHERE tenant_id = :t", t=bot.tenant)
        assert not [r for r in rows if marker in r[0]], table
    for row in bot.world.sql("SELECT ciphertext FROM mcp_server_secrets WHERE tenant_id = :t", t=bot.tenant):
        assert marker.encode() not in bytes(row[0])


# ------------------------------------------------------------------------------------------------------ connect


def test_card_names_the_host_the_headers_and_asks_for_a_pick_each(bot):
    call, _ = card_for(bot, "mcp_server.connect", {
        "name": "crm-docs", "url": URL,
        "headers": [{"name": "Authorization", "scheme": "Bearer"}, {"name": "X-Api-Key"}]})
    row = proposal(bot, call)
    assert row.tier == 3 and "Connect MCP server 'crm-docs'" in row.summary
    assert "mcp.example.com" in row.summary and "'Authorization'" in row.summary and "'X-Api-Key'" in row.summary
    assert "none is given it by this card" in row.summary
    fields = [(f["name"], f["kind"], f.get("source")) for f in row.card["inputs"]]
    assert fields == [("confirm", "confirm_name", None), ("header.authorization", "choice", "secrets"),
                      ("header.x-api-key", "choice", "secrets")]
    assert row.card["target"]["name"] == "crm-docs" and servers(bot) == []


def test_connect_sends_only_references_and_never_a_value(bot, monkeypatch):
    store(bot, "docs-token")
    store(bot, "docs-key")
    sent: list[dict] = []
    real = McpServerService.connect_remote
    monkeypatch.setattr(McpServerService, "connect_remote",
                        lambda self, tenant, payload: (sent.append(payload), real(self, tenant, payload))[1])
    call, card_hash = card_for(bot, "mcp_server.connect", {
        "name": "crm-docs", "url": URL,
        "headers": [{"name": "Authorization", "scheme": "Bearer"}, {"name": "X-Api-Key"}]})
    r = approve(bot, call, card_hash, {
        "confirm": "crm-docs", "header.authorization": "docs-token", "header.x-api-key": "docs-key"})
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    assert sent == [{"name": "crm-docs", "url": URL,
                     "headers": {"Authorization": "Bearer secret:docs-token", "X-Api-Key": "secret:docs-key"}}]
    [made] = servers(bot)
    assert made["name"] == "crm-docs" and made["header_names"] == ["authorization", "x-api-key"]
    assert proposal(bot, call).status == "succeeded" and made["id"] == proposal(bot, call).ids["server_id"]
    assert ("operation.mcp_server.connect", "success") in {(a, o) for a, o, *_ in audit(bot)}
    scan(bot, FAKE_STORED)


def test_a_pick_of_a_missing_secret_is_input_invalid_and_nothing_is_claimed(bot):
    call, card_hash = card_for(bot, "mcp_server.connect", {
        "name": "crm-docs", "url": URL, "headers": [{"name": "Authorization", "scheme": "Bearer"}]})
    r = approve(bot, call, card_hash, {"confirm": "crm-docs", "header.authorization": "no-such-secret"})
    assert r.status_code == 422 and r.json()["code"] == "input_invalid", r.text
    assert "no-such-secret" not in r.text
    assert proposal(bot, call).status == "open" and decision_event(bot, call) is None and servers(bot) == []
    r = approve(bot, call, card_hash, {"confirm": "crm-docs"})
    assert r.status_code == 422 and r.json()["code"] == "input_required", r.text


@pytest.mark.parametrize("url", [
    "http://mcp.example.com/mcp", "https://user:pw-marker-1@mcp.example.com/mcp", "https://mcp.example.com/mcp?key=pw-marker-2",
    "https://mcp.example.com/mcp#pw-marker-3",
])
def test_an_http_url_a_url_with_user_info_or_a_query_is_refused_at_assess(bot, url):
    answer = assess(bot, "mcp_server.connect", {"name": "crm-docs", "url": url})
    assert answer["status"] == "refused" and answer["code"] == "url_refused", answer
    assert "pw-marker" not in str(answer)


def test_a_host_the_outbound_policy_blocks_is_refused_at_assess(bot):
    from eap_api.routes.mcp_servers import get_outbound_policy
    from eap_secrets.outbound import OutboundPolicy

    async def private(host: str, port: int) -> list[str]:
        return ["10.1.2.3"]

    bot.world.app.dependency_overrides[get_outbound_policy] = lambda: OutboundPolicy(resolver=private)
    answer = assess(bot, "mcp_server.connect", {"name": "crm-docs", "url": "https://internal.example.com/mcp"})
    assert answer["status"] == "refused", answer


def test_headers_the_client_sets_itself_or_named_twice_are_refused(bot):
    reserved = assess(bot, "mcp_server.connect", {"name": "a", "url": URL, "headers": [{"name": "Host"}]})
    assert reserved["status"] == "refused", reserved
    twice = assess(bot, "mcp_server.connect", {"name": "a", "url": URL, "headers": [{"name": "X-Key"}, {"name": "x-key"}]})
    assert (twice["status"], twice["code"]) == ("refused", "invalid_arguments")
    many = assess(bot, "mcp_server.connect", {"name": "a", "url": URL, "headers": [{"name": f"X-H{i}"} for i in range(8)]})
    assert (many["status"], many["code"]) == ("refused", "invalid_arguments")


def test_name_taken_before_the_card_is_refused_and_after_it_is_changed_since_card(bot):
    first = card_for(bot, "mcp_server.connect", {"name": "crm-docs", "url": URL})
    with bot.world.rest() as c:
        r = c.post("/mcp-servers", json={"name": "crm-docs", "url": URL}, headers=bot.headers)
        assert r.status_code == 201, r.text
    answer = assess(bot, "mcp_server.connect", {"name": "crm-docs", "url": URL})
    assert (answer["status"], answer["code"]) == ("refused", "name_taken"), answer
    r = approve(bot, *first, {"confirm": "crm-docs"})
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert len(servers(bot)) == 1


def test_the_service_refusing_at_approval_is_a_failed_result_with_its_code(bot, monkeypatch):
    call, card_hash = card_for(bot, "mcp_server.connect", {"name": "crm-docs", "url": URL})

    def refuse(self, tenant, payload):
        from eap_run_store.definition_errors import DefinitionConflict

        raise DefinitionConflict("an MCP server with this name already exists", code="name_taken")

    monkeypatch.setattr(McpServerService, "connect_remote", refuse)
    r = approve(bot, call, card_hash, {"confirm": "crm-docs"})
    assert r.status_code == 200 and r.json()["operation"]["status"] == "failed", r.text
    assert proposal(bot, call).status == "failed" and proposal(bot, call).code == "name_taken"
    assert servers(bot) == []


def test_approver_without_create_gets_403_and_nothing_is_written(bot, monkeypatch):
    call, card_hash = card_for(bot, "mcp_server.connect", {"name": "crm-docs", "url": URL})
    real = Access.require

    def require(self, action, kind, resource_id):
        if (action, kind) == ("create", "mcp_server"):
            raise Forbidden("You may not create this.", code="forbidden")
        return real(self, action, kind, resource_id)

    monkeypatch.setattr(Access, "require", require)
    r = approve(bot, call, card_hash, {"confirm": "crm-docs"})
    assert r.status_code == 403, r.text
    monkeypatch.undo()
    assert proposal(bot, call).status == "open" and servers(bot) == []


def test_connect_in_the_person_walk(bot):
    call, card_hash = card_for(bot, "mcp_server.connect", {"name": "crm-docs", "url": URL})
    r = approve(bot, call, card_hash, {"confirm": "crm-docs"}, headers=person(bot, "bob"))
    assert r.status_code == 403 and r.json()["code"] == "tier3_needs_person", r.text
    wrong = approve(bot, call, card_hash, {"confirm": "other-name"})
    assert wrong.status_code == 422 and wrong.json()["code"] == "input_invalid", wrong.text
    assert servers(bot) == [] and proposal(bot, call).status == "open"
    entry = OPERATIONS.get("mcp_server.connect")
    assert entry is not None and entry.tier == 3
    assert (proposal(bot, call).expires_at - proposal(bot, call).created_at).total_seconds() <= 3600 + 5


# ------------------------------------------------------------------------------------------------------ install


def test_card_lists_the_image_the_variables_and_the_secret_fields(bot):
    entry = seed(bot)
    call, _ = card_for(bot, "mcp_server.install", {"catalog_name": entry.name, "name": "example", "env": {"REGION": "eu"}})
    row = proposal(bot, call)
    assert row.tier == 3 and "Install MCP server 'example' from the catalog" in row.summary
    assert "REGION = eu" in row.summary and "API_TOKEN: a secret you type (required)" in row.summary
    assert "from image" in row.summary and "version 1.2.3" in row.summary
    fields = [(f["name"], f["kind"], f["required"]) for f in row.card["inputs"]]
    assert fields == [("confirm", "confirm_name", True), ("env.API_TOKEN", "secret", True)]
    assert servers(bot) == []


def test_a_typed_value_is_sealed_with_the_server_and_nowhere_else(bot, caplog):
    caplog.set_level(logging.DEBUG)
    entry = seed(bot)
    call, card_hash = card_for(bot, "mcp_server.install", {"catalog_name": entry.name, "name": "example", "env": {"REGION": "eu"}})
    r = approve(bot, call, card_hash, {"confirm": "example", "env.API_TOKEN": FAKE_VALUE})
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    assert FAKE_VALUE not in r.text and FAKE_VALUE not in caplog.text
    [made] = servers(bot)
    assert made["name"] == "example" and made["runtime"] == "managed" and made["env_names"] == ["API_TOKEN", "REGION"]
    sealed = bot.world.sql(
        "SELECT header_name, kind FROM mcp_server_secrets WHERE tenant_id = :t AND server_id = :s", t=bot.tenant, s=made["id"])
    assert [tuple(row) for row in sealed] == [("API_TOKEN", "env")]
    scan(bot, FAKE_VALUE)
    with bot.world.rest() as c:  # nothing a reader sees has it either
        for path in (f"/mcp-servers/{made['id']}", f"/mcp-servers/{made['id']}/runtime", "/mcp-servers"):
            assert FAKE_VALUE not in c.get(path, headers=bot.headers).text
    assert ("operation.mcp_server.install", "success") in {(a, o) for a, o, *_ in audit(bot)}


def test_a_value_for_a_declared_secret_variable_in_the_models_args_is_refused(bot):
    entry = seed(bot)
    for env in ({"API_TOKEN": FAKE_VALUE}, {"API_TOKEN": "secret:docs-token"}, {"REGION": "secret:docs-token"}):
        answer = assess(bot, "mcp_server.install", {"catalog_name": entry.name, "env": env})
        assert (answer["status"], answer["code"]) == ("refused", "secret_value_refused"), (env, answer)
        assert FAKE_VALUE not in str(answer)
    assert not bot.world.sql("SELECT 1 FROM operation_proposals WHERE tenant_id = :t AND status = 'open'", t=bot.tenant)
    scan(bot, FAKE_VALUE)


def test_an_undeclared_variable_and_an_unknown_entry_are_refused(bot):
    entry = seed(bot)
    undeclared = assess(bot, "mcp_server.install", {"catalog_name": entry.name, "env": {"NOPE": "x"}})
    assert undeclared["status"] == "refused" and "NOPE" in undeclared["message"], undeclared
    unknown = assess(bot, "mcp_server.install", {"catalog_name": "io.example/not-there"})
    assert unknown["status"] == "refused", unknown


def test_catalog_entry_withdrawn_after_the_card_is_changed_since_card(bot):
    entry = seed(bot)
    call, card_hash = card_for(bot, "mcp_server.install", {"catalog_name": entry.name, "name": "example"})
    bot.world.seed(entry.model_copy(update={"status": "deleted"}))
    r = approve(bot, call, card_hash, {"confirm": "example", "env.API_TOKEN": FAKE_VALUE})
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert servers(bot) == []
    scan(bot, FAKE_VALUE)


def test_a_missing_required_secret_is_input_required_and_a_wrong_name_input_invalid(bot):
    entry = seed(bot)
    call, card_hash = card_for(bot, "mcp_server.install", {"catalog_name": entry.name, "name": "example"})
    r = approve(bot, call, card_hash, {"confirm": "example"})
    assert r.status_code == 422 and r.json()["code"] == "input_required" and r.json()["field"] == "env.API_TOKEN", r.text
    r = approve(bot, call, card_hash, {"confirm": "wrong", "env.API_TOKEN": FAKE_VALUE})
    assert r.status_code == 422 and r.json()["code"] == "input_invalid" and FAKE_VALUE not in r.text, r.text
    assert proposal(bot, call).status == "open" and servers(bot) == []


def test_a_typed_reference_is_input_invalid_and_nothing_is_claimed(bot):
    entry = seed(bot)
    call, card_hash = card_for(bot, "mcp_server.install", {"catalog_name": entry.name, "name": "example"})
    r = approve(bot, call, card_hash, {"confirm": "example", "env.API_TOKEN": "secret:fake-missing-marker-3b2c19"})
    assert r.status_code == 422 and r.json()["code"] == "input_invalid", r.text
    assert "fake-missing-marker" not in r.text
    assert proposal(bot, call).status == "open" and servers(bot) == []


def test_a_secret_value_too_short_to_scrub_is_input_invalid(bot):
    entry = seed(bot)
    call, card_hash = card_for(bot, "mcp_server.install", {"catalog_name": entry.name, "name": "example"})
    r = approve(bot, call, card_hash, {"confirm": "example", "env.API_TOKEN": "ab"})
    assert r.status_code == 422 and r.json()["code"] == "input_invalid" and r.json()["field"] == "env.API_TOKEN", r.text
    assert proposal(bot, call).status == "open" and servers(bot) == []


def test_the_failed_install_leaves_no_server_and_no_value(bot, monkeypatch):
    entry = seed(bot)
    call, card_hash = card_for(bot, "mcp_server.install", {"catalog_name": entry.name, "name": "example"})

    def refuse(self, tenant, payload):
        from eap_run_store.definition_errors import DefinitionInvalid

        raise DefinitionInvalid(f"env: the registry refused {payload['env']['API_TOKEN']}")  # a service may echo

    monkeypatch.setattr(McpServerService, "install_from_catalog", refuse)
    r = approve(bot, call, card_hash, {"confirm": "example", "env.API_TOKEN": FAKE_VALUE})
    assert r.status_code == 200 and r.json()["operation"]["status"] == "failed", r.text
    assert FAKE_VALUE not in r.text
    row = proposal(bot, call)
    assert row.status == "failed" and FAKE_VALUE not in (row.message or "")
    assert servers(bot) == [] and bot.world.runtime.specs == []
    scan(bot, FAKE_VALUE)


def test_remote_entry_takes_picks_not_typed_values(bot):
    entry = seed(bot, packages=[], remotes=[{"type": "streamable-http", "url": "https://remote.example.com/mcp"}])
    store(bot, "remote-token")
    call, card_hash = card_for(bot, "mcp_server.install", {
        "catalog_name": entry.name, "name": "remote-one", "headers": [{"name": "Authorization", "scheme": "Bearer"}]})
    row = proposal(bot, call)
    assert [(f["name"], f["kind"]) for f in row.card["inputs"]] == [("confirm", "confirm_name"), ("header.authorization", "choice")]
    assert "remote.example.com" in row.summary
    r = approve(bot, call, card_hash, {"confirm": "remote-one", "header.authorization": "remote-token"})
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    [made] = servers(bot)
    assert made["runtime"] == "external" and made["url"] == "https://remote.example.com/mcp"
    assert made["header_names"] == ["authorization"]
    scan(bot, FAKE_STORED)
    with_env = assess(bot, "mcp_server.install", {"catalog_name": entry.name, "env": {"X": "y"}})
    assert with_env["status"] == "refused", with_env


def test_headers_on_a_package_are_refused(bot):
    entry = seed(bot)
    answer = assess(bot, "mcp_server.install", {"catalog_name": entry.name, "headers": [{"name": "Authorization"}]})
    assert answer["status"] == "refused", answer


def test_a_package_with_more_secret_variables_than_a_card_can_ask_for_is_refused(bot):
    variables = [{"name": f"SECRET_{i}", "required": True, "secret": True} for i in range(8)]
    entry = seed(bot, packages=[{"registry_type": "npm", "identifier": "@example/many", "version": "1.0.0",
                                 "transport": "stdio", "environment_variables": variables}])
    answer = assess(bot, "mcp_server.install", {"catalog_name": entry.name})
    assert (answer["status"], answer["code"]) == ("refused", "too_many_inputs"), answer


def test_install_in_the_person_walk(bot):
    entry = seed(bot)
    call, card_hash = card_for(bot, "mcp_server.install", {"catalog_name": entry.name, "name": "example"})
    r = approve(bot, call, card_hash, {"confirm": "example", "env.API_TOKEN": FAKE_VALUE}, headers=person(bot, "bob"))
    assert r.status_code == 403 and r.json()["code"] == "tier3_needs_person", r.text
    assert servers(bot) == [] and proposal(bot, call).status == "open"
    scan(bot, FAKE_VALUE)
