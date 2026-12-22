"""A secret a run has used is masked in every later tool result and failure of the same run tree
(eap_worker.guarded_call, step 6): the value may come back from a tool that was never given it (a stateful
server, such as a browser showing what was typed). All secret values are obviously fake."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from eap_iam.testing import FakeGrantEngine
from eap_run_store.secrets import SecretStore
from eap_secrets import load_keyring
from eap_secrets.redaction import cut_redacted, secret_variants
from pydantic_ai.exceptions import ModelRetry, ToolFailed
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturn, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import create_engine, text

from eap_worker import grants, models
from eap_worker.guarded_call import MCP_POLICY, ToolPolicy, guarded_agent_call, guarded_call, secret_values
from worker_tests.conftest import APP_VERSION, cleanup_tenant, enqueue_run, event_rows, wait_terminal
from worker_tests.mcp_helpers import LocalMcpServer, mcp_spec, register_mcp_server
from worker_tests.test_secrets_request import FAKE, everything_recorded
from worker_tests.test_tool_approval import decide, wait_waiting
from worker_tests.test_workflow_mcp_tool_step import finish, mcp_step, output_of, publish
from worker_tests.workflow_run_helpers import cleanup_definitions, publish_agent

NAME = "pwd-example"
REF = f"secret:{NAME}"
SECRETS = ToolPolicy(secrets=MCP_POLICY.secrets)


@pytest.fixture
def cleanup(worker, tenant, mcp_env):
    tenants = [tenant]
    yield tenants
    with worker.engine.begin() as conn:
        for t in tenants:
            conn.execute(text("DELETE FROM tenant_secrets WHERE tenant_id = :t"), {"t": t})
    for t in tenants:
        cleanup_tenant(worker.engine, t)
        cleanup_definitions(worker.engine, t)


def store(worker, tenant: str, value: str = FAKE, name: str = NAME) -> None:
    SecretStore(worker.engine, load_keyring()).put(tenant, name, value, "alice")


def new_run(worker, tenant: str, *, parent: uuid.UUID | None = None, kind: str = "agent") -> uuid.UUID:
    """A run row of `kind`; `parent` makes it a child run."""
    run_id = uuid.uuid4()
    worker.run_store.create_run(tenant, uuid.uuid4(), 1, "{}", run_id)
    becomes = {
        "agent": "kind = kind",
        "workflow": "kind = 'workflow', agent_id = NULL, agent_version = NULL, workflow_id = gen_random_uuid(),"
                    " workflow_version = 1",
        "tool": "kind = 'tool', agent_id = NULL, agent_version = NULL, tool_id = 't'",
    }[kind]
    with worker.engine.begin() as conn:
        conn.execute(text(f"UPDATE runs SET {becomes} WHERE id = :i"), {"i": str(run_id)})
        if parent is not None:
            conn.execute(text("UPDATE runs SET parent_run_id = :p, parent_step_id = :s WHERE id = :i"),
                         {"p": str(parent), "s": str(run_id), "i": str(run_id)})
    return run_id


def call(worker, tenant, run_id, args=None, result: Any = None, *, engine: Any = None, raises=None, policy=SECRETS):
    def invoke(resolved):
        if raises is not None:
            raise raises
        return result

    return guarded_call(tenant_id=tenant, run_id=run_id, policy=policy, args=args or {}, invoke=invoke,
                        engine=engine or worker.engine)


def use(worker, tenant, run_id, name: str = NAME) -> None:
    call(worker, tenant, run_id, {"text": f"secret:{name}"}, "typed")


PAGE = {"field": f"value={FAKE}", "items": [FAKE]}


def test_a_later_result_without_arguments_is_masked(worker, tenant, cleanup):
    store(worker, tenant)
    run_id = new_run(worker, tenant)
    use(worker, tenant, run_id)
    assert call(worker, tenant, run_id, result=PAGE) == {"field": "value=[REDACTED]", "items": ["[REDACTED]"]}


@pytest.mark.parametrize("error", [RuntimeError(f"bad {FAKE}"), ToolFailed(f"bad {FAKE}"), ModelRetry(f"bad {FAKE}")])
def test_a_later_failure_message_is_masked(worker, tenant, cleanup, error):
    store(worker, tenant)
    run_id = new_run(worker, tenant)
    use(worker, tenant, run_id)
    with pytest.raises(type(error)) as caught:
        call(worker, tenant, run_id, raises=error)
    assert FAKE not in str(caught.value) and "[REDACTED]" in str(caught.value)


def _agent(worker, tenant, run_id, result: Any = None, raises=None):
    """A built-in agent tool's call (no arguments that name a secret)."""
    deps = SimpleNamespace(tenant_id=tenant, run_id=run_id, guarded_calls=False)
    ctx = SimpleNamespace(deps=deps, run_step=2, tool_call_id="c1")

    async def tool(args):
        if raises is not None:
            raise raises
        return result

    return asyncio.run(guarded_agent_call(ctx, ToolPolicy(), {}, tool, engine=worker.engine))


def test_a_built_in_tool_after_a_secret_was_used_is_masked(worker, tenant, cleanup):
    store(worker, tenant)
    run_id = new_run(worker, tenant)
    use(worker, tenant, run_id)
    assert _agent(worker, tenant, run_id, PAGE)["items"] == ["[REDACTED]"]
    with pytest.raises(RuntimeError) as caught:
        _agent(worker, tenant, run_id, raises=ValueError(f"bad {FAKE}"))
    assert FAKE not in str(caught.value)


def test_a_tool_return_stays_one_and_is_masked(worker, tenant, cleanup):
    store(worker, tenant)
    run_id = new_run(worker, tenant)
    use(worker, tenant, run_id)
    out = _agent(worker, tenant, run_id, ToolReturn(return_value=f"found {FAKE}", content=f"see {FAKE}",
                                                    metadata={"records": ["r1"], "note": FAKE}))
    assert out == ToolReturn(return_value="found [REDACTED]", content="see [REDACTED]",
                             metadata={"records": ["r1"], "note": "[REDACTED]"})


def test_a_tool_that_cuts_its_own_result_gets_the_earlier_values(worker, tenant, cleanup):
    store(worker, tenant)
    run_id = new_run(worker, tenant)
    use(worker, tenant, run_id)

    def invoke(resolved):
        return cut_redacted(f"xx{FAKE}yy", secret_variants(secret_values()), 6)

    out = guarded_call(tenant_id=tenant, run_id=run_id, policy=SECRETS, args={}, invoke=invoke, engine=worker.engine)
    assert FAKE[:4] not in out


def test_a_new_process_still_masks(worker, tenant, cleanup):
    """The names come from the database, so a recovered run whose earlier call was replayed masks too."""
    store(worker, tenant)
    run_id = new_run(worker, tenant)
    use(worker, tenant, run_id)
    grants._cache.clear()
    engine = create_engine(worker.engine.url)
    try:
        assert call(worker, tenant, run_id, result=FAKE, engine=engine) == "[REDACTED]"
    finally:
        engine.dispose()


def test_an_engine_with_grants_masks_the_same_way(worker, tenant, cleanup, monkeypatch):
    store(worker, tenant)
    run_id = new_run(worker, tenant)
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    monkeypatch.setattr(grants, "_engine", FakeGrantEngine())
    grants._cache.clear()
    worker.run_store.claim_grant_set(tenant, run_id, {"enforced": True, "subject": {"kind": "agent", "id": "a"},
                                                      "secrets": [NAME], "mcp_servers": []})
    use(worker, tenant, run_id)
    assert call(worker, tenant, run_id, result=FAKE) == "[REDACTED]"


def test_a_workflow_and_its_child_runs_share_the_names(worker, tenant, cleanup):
    store(worker, tenant)
    parent = new_run(worker, tenant, kind="workflow")
    child = new_run(worker, tenant, parent=parent)
    sibling = new_run(worker, tenant, parent=parent)
    use(worker, tenant, child)
    assert call(worker, tenant, parent, result=FAKE) == "[REDACTED]"
    assert call(worker, tenant, sibling, result=FAKE) == "[REDACTED]"
    other = new_run(worker, tenant, kind="workflow")
    use(worker, tenant, other)
    assert call(worker, tenant, new_run(worker, tenant, parent=other), result=FAKE) == "[REDACTED]"


def test_runs_below_another_kind_of_parent_do_not_share_the_names(worker, tenant, cleanup):
    """The case runs of an eval run are separate runs: sharing stops below a parent that is no agent or workflow."""
    store(worker, tenant)
    suite = new_run(worker, tenant, kind="tool")
    first, second = new_run(worker, tenant, parent=suite), new_run(worker, tenant, parent=suite)
    use(worker, tenant, first)
    assert call(worker, tenant, second, result=FAKE) == FAKE


def test_another_runs_and_another_tenants_secrets_are_not_used(worker, tenant, cleanup):
    other = f"t_{uuid.uuid4().hex[:10]}"
    cleanup.append(other)
    store(worker, tenant)
    store(worker, other, "other-fake-value-123")
    mine = new_run(worker, tenant)
    use(worker, tenant, mine)
    unrelated, theirs = new_run(worker, tenant), new_run(worker, other)
    assert call(worker, tenant, unrelated, result=FAKE) == FAKE
    assert call(worker, other, theirs, result=FAKE) == FAKE
    assert call(worker, other, mine, result="other-fake-value-123") == "other-fake-value-123"  # not my run


def test_a_run_that_used_no_secret_gets_its_result_unchanged(worker, tenant, cleanup):
    store(worker, tenant)
    run_id = new_run(worker, tenant)
    result = SimpleNamespace(field=FAKE)
    assert call(worker, tenant, run_id, result=result) is result
    assert _agent(worker, tenant, run_id, result) is result
    error = ValueError(FAKE)
    with pytest.raises(ValueError) as caught:
        call(worker, tenant, run_id, raises=error)
    assert caught.value is error


def test_a_deleted_or_undecryptable_secret_does_not_fail_a_later_call(worker, tenant, cleanup, caplog):
    store(worker, tenant)
    store(worker, tenant, "broken-fake-value-456", "broken")
    run_id = new_run(worker, tenant)
    use(worker, tenant, run_id)
    use(worker, tenant, run_id, "broken")
    SecretStore(worker.engine, None).delete(tenant, NAME)
    with worker.engine.begin() as conn:
        conn.execute(text("UPDATE tenant_secrets SET ciphertext = :c WHERE tenant_id = :t AND name = 'broken'"),
                     {"c": b"\x00" * 40, "t": tenant})
    with caplog.at_level(logging.WARNING, "eap_worker.guarded_call"):
        assert call(worker, tenant, run_id, result="fine") == "fine"
    assert "secret_unreadable" in caplog.text and "broken" in caplog.text
    assert "secret_not_found" in caplog.text and NAME in caplog.text
    assert FAKE not in caplog.text and "broken-fake" not in caplog.text


# -- through a real stateful MCP server ----------------------------------------------------------------------------


def _two_calls() -> FunctionModel:
    """type_text with the reference, then read_page with no argument, then a final answer."""

    def respond(messages, info):
        done = sum(isinstance(p, ToolReturnPart) for m in messages if isinstance(m, ModelRequest) for p in m.parts)
        if done == 0:
            return ModelResponse(parts=[ToolCallPart("mcp__orders__type_text", {"text": REF})])
        if done == 1:
            return ModelResponse(parts=[ToolCallPart("mcp__orders__read_page", {})])
        return ModelResponse(parts=[TextPart("done")])

    async def stream(messages, info):
        from pydantic_ai.models.function import DeltaToolCall

        part = respond(messages, info).parts[0]
        if isinstance(part, ToolCallPart):
            yield {0: DeltaToolCall(name=part.tool_name, json_args=json.dumps(part.args))}
        else:
            yield part.content

    return FunctionModel(respond, stream_function=stream, model_name="scripted-two-calls")


def test_an_agent_run_masks_what_a_stateful_server_shows_later(worker, client, tenant, cleanup, monkeypatch):
    monkeypatch.setattr(models, "scripted_mcp_model", _two_calls)
    store(worker, tenant)
    with LocalMcpServer(form=True) as server:
        register_mcp_server(worker.engine, tenant, "orders", server.url)
        spec = mcp_spec(("orders", "type_text"), ("orders", "read_page"), model="mcp")
        agent_id = publish_agent(worker.engine, tenant, spec)
        run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec, app_version=APP_VERSION,
                             input_text="go", agent_id=uuid.UUID(agent_id))
        (waiting,) = wait_waiting(worker, run_id)
        decide(worker, client, tenant, run_id, waiting["tool_call_id"])
        run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    assert server.calls == [("type_text", {"text": FAKE}), ("read_page", {})]
    results = [d["content"] for _s, _k, t, d in event_rows(worker.engine, run_id) if t == "tool_result"]
    assert results[-1] == {"field": "[REDACTED]"}
    assert FAKE not in everything_recorded(worker, tenant, run_id)
    with worker.engine.connect() as conn:
        rows = conn.execute(text("SELECT result::text FROM side_effects WHERE tenant_id = :t"), {"t": tenant})
        ledger = [r[0] for r in rows]
    assert len(ledger) == 2 and all(FAKE not in r for r in ledger)


def test_two_workflow_mcp_steps_mask_the_second_output(worker, client, tenant, cleanup):
    store(worker, tenant)
    with LocalMcpServer(form=True) as server:
        ids = publish(worker, tenant, server,
                      mcp_step("type_text", "fill", {"text": REF}, next="look"),
                      mcp_step("read_page", "look", {}))
        run = finish(worker, client, tenant, ids)
    assert run["status"] == "completed", run["error"]
    assert server.calls[0] == ("type_text", {"text": FAKE})
    assert output_of(worker, run, "look") == {"field": "[REDACTED]"}
    assert FAKE not in everything_recorded(worker, tenant, run["_id"])
