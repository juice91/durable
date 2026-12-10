"""`/api/v1/agent-operations/{find,assess,result}`: the door. A live run's token with `operations.propose` opens it,
nothing else does, and the body is guarded before the service sees it."""

from __future__ import annotations

import pytest

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import cleanup  # noqa: F401 - fixture
from .test_operations_assess import (  # noqa: F401 - fixtures
    bot,
    clean_proposals,
    ok,
    post,
    propose,
    proposer,
    refused_http,
    touch,
)

pytestmark = requires_pg

PATHS = ("find", "assess", "result")


def test_only_a_run_token_is_accepted(bot):
    with bot.world.rest() as c:
        for path in PATHS:
            url = f"/agent-operations/{path}"
            assert c.post(url, json={"args": {}}).status_code == 401  # no credential
            assert c.post(url, json={"args": {}}, headers=bot.headers).status_code == 401  # a person's bearer
            assert c.post(url, json={"args": {}}, headers={"Authorization": "Bearer nonsense"}).status_code == 401
            key = bot.world.make_key(bot.headers, scopes=["manage"])
            assert c.post(url, json={"args": {}}, headers={"Authorization": f"Bearer {key}"}).status_code == 401
            assert c.get(url, headers={"Authorization": f"Bearer {bot.token()}"}).status_code == 405


def test_a_run_without_the_capability_or_an_ended_one_is_refused(world, secrets_key, cleanup, bot):  # noqa: F811
    plain = proposer(world, secrets_key, tools=("workflows.manage",))  # manages workflows, proposes nothing
    for path in PATHS:
        assert post(plain, path, {}, call="c1").status_code == 401
    ended = bot.new_run()
    world.sql("UPDATE runs SET status = 'completed' WHERE id = :r", r=ended)
    assert post(bot, "find", run_id=ended).status_code == 401
    assert refused_http(bot, "find", token=bot.token(tenant=plain.tenant))[0] == 401  # another tenant's claim
    with world.rest() as c:  # the operation token opens no workflow management, and the other way round
        assert c.post("/agent-workflows/list", json={"args": {}},
                      headers={"Authorization": f"Bearer {bot.token()}"}).status_code == 401


def test_the_three_paths_answer_result(bot):
    assert "operations" in ok(bot, "find")
    call, card = propose(bot)
    assert set(card) == {"status", "card_hash", "summary", "proposal_id", "expires_at"}
    assert ok(bot, "result", call=call)["status"] == "pending"
    r = post(bot, "assess", {"operation": "test.touch", "args": {"thing_id": "t"}, "why": "w"}, call="c9")
    assert list(r.json()) == ["result"]


def test_a_body_with_unknown_fields_or_a_bad_call_id_is_refused(bot):
    with bot.world.rest() as c:
        headers = {"Authorization": f"Bearer {bot.token()}"}
        assert c.post("/agent-operations/find", json={"args": {}, "surprise": 1}, headers=headers).status_code == 422
        assert c.post("/agent-operations/find", json={"args": {}, "tool_call_id": ""}, headers=headers).status_code == 422
        assert c.post("/agent-operations/find", json={"args": {}, "tool_call_id": "x" * 257}, headers=headers).status_code == 422
        assert c.post("/agent-operations/find", json={"args": []}, headers=headers).status_code == 422
    assert refused_http(bot, "assess", {"operation": "test.touch", "args": {"thing_id": "t"}, "why": "w"})[0] == 422  # no call id


def test_oversize_and_deep_bodies_are_refused_before_the_service(bot):
    with bot.world.rest() as c:
        headers = {"Authorization": f"Bearer {bot.token()}"}
        big = c.post("/agent-operations/assess", content=b'{"args": {"why": "' + b"x" * (300 * 1024) + b'"}}',
                     headers={**headers, "Content-Type": "application/json"})
        assert big.status_code == 413
        deep = "[" * 60 + "]" * 60
        nested = c.post("/agent-operations/assess", content=('{"args": {"operation": ' + deep + '}}').encode(),
                        headers={**headers, "Content-Type": "application/json"})
        assert nested.status_code == 422
        nul = c.post("/agent-operations/assess", json={"args": {"why": "a\u0000b"}, "tool_call_id": "c1"}, headers=headers)
        assert nul.status_code in (200, 422)  # a character Postgres cannot store: a refusal
    rows = bot.world.sql("SELECT status, args, card FROM operation_proposals WHERE tenant_id = :t", t=bot.tenant)
    assert [tuple(r) for r in rows] in ([], [("refused", {}, None)])  # never a card, never the arguments


def test_the_paths_are_in_the_openapi_document(bot):
    paths = bot.world.app.openapi()["paths"]
    for path in PATHS:
        assert "post" in paths[f"/api/v1/agent-operations/{path}"]
