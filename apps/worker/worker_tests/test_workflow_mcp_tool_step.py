"""The `mcp_tool` workflow step at run time (eap_worker.workflow_mcp): one tool of a registered MCP server, called
through the guard with fixed arguments.

The worker, DBOS, the run store and the MCP server (FastMCP over HTTP on 127.0.0.1) are real; the published version is
pinned from what the server lists, as publish does. All secret values are obviously fake."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from eap_iam.testing import FakeGrantEngine
from eap_run_store import PostgresSideEffectStore
from eap_run_store.mcp_publish import with_pins
from eap_schemas.workflows import WorkflowSpec
from eap_secrets import load_keyring
from sqlalchemy import text

from eap_worker import grants
from eap_worker.mcp_listing import mcp_listings
from worker_tests.conftest import APP_VERSION, event_rows, wait_terminal
from worker_tests.mcp_helpers import LocalMcpServer, register_mcp_server
from worker_tests.test_secrets_request import FAKE, everything_recorded
from worker_tests.workflow_run_helpers import cleanup_definitions, enqueue_workflow_run, publish_workflow


@pytest.fixture
def defs(worker, tenant, mcp_env):
    yield
    with worker.engine.begin() as conn:
        conn.execute(text("DELETE FROM tenant_secrets WHERE tenant_id = :t"), {"t": tenant})
        conn.execute(text("DELETE FROM mcp_server_secrets WHERE tenant_id = :t"), {"t": tenant})
        conn.execute(text("DELETE FROM mcp_servers WHERE tenant_id = :t"), {"t": tenant})
    cleanup_definitions(worker.engine, tenant)


def mcp_step(tool: str = "cancel_order", sid: str = "act", args: dict[str, Any] | None = None, **extra: Any):
    args = {"order_id": {"$ref": "input.order"}} if args is None else args
    return {"id": sid, "type": "mcp_tool", "server": "orders", "tool": tool, "input": args, **extra}


def definition(*steps: dict[str, Any]) -> dict[str, Any]:
    steps = steps or (mcp_step(),)
    schema = {"type": "object", "properties": {"order": {}}, "required": ["order"]}
    return {"name": "Orders", "input_schema": schema, "start": steps[0]["id"], "steps": list(steps)}


def pinned(worker, tenant: str, spec: dict[str, Any]) -> dict[str, Any]:
    model = WorkflowSpec.model_validate(spec)
    return with_pins(model, mcp_listings(worker.engine, tenant, model)).model_dump(mode="json")


def publish(worker, tenant: str, server, *steps: dict[str, Any]) -> tuple[str, str, str]:
    """Register `server` as `orders` and publish a pinned workflow; (server_id, workflow_id, version_id)."""
    server_id = register_mcp_server(worker.engine, tenant, "orders", server.url)
    return (server_id, *publish_workflow(worker.engine, tenant, pinned(worker, tenant, definition(*steps))))


def start(worker, client, tenant, ids, order: Any = "A-1", run_id: uuid.UUID | None = None) -> uuid.UUID:
    _server, workflow_id, version_id = ids
    return enqueue_workflow_run(client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id,
                                version_id=version_id, input_value={"order": order}, app_version=APP_VERSION,
                                run_id=run_id)


def finish(worker, client, tenant, ids, order: Any = "A-1") -> dict[str, Any]:
    run_id = start(worker, client, tenant, ids, order)
    return {**wait_terminal(worker.run_store, tenant, run_id), "_id": run_id}


def output_of(worker, run, sid: str = "act") -> Any:
    (data,) = [d for _s, k, _t, d in event_rows(worker.engine, run["_id"]) if k == f"step:{sid}:completed"]
    return data["output"]


def ledger(worker, run) -> list[str]:
    with worker.engine.connect() as conn:
        rows = conn.execute(text("SELECT key FROM side_effects WHERE key LIKE :p ORDER BY key"),
                            {"p": f"{run['_id']}:%"})
        return [r.key for r in rows]


def failure(worker, run, sid: str = "act") -> tuple[str, str]:
    """(error_code, message) of the step that failed."""
    (data,) = [d for _s, k, _t, d in event_rows(worker.engine, run["_id"]) if k == f"step:{sid}:failed"]
    return data["error_code"], data["error"]


def test_the_tool_is_called_once_and_its_structured_content_is_the_output(worker, client, tenant, defs, local_mcp_server):
    ids = publish(worker, tenant, local_mcp_server, mcp_step("lookup_order"))
    run = finish(worker, client, tenant, ids)
    assert run["status"] == "completed", run["error"]
    assert local_mcp_server.calls == [("lookup_order", {"order_id": "A-1"})]
    assert output_of(worker, run) == {"order_id": "A-1", "status": "shipped"}
    assert ledger(worker, run) == [f"{run['_id']}:act"]  # no read-only hint: on the ledger


def test_a_read_only_tool_is_not_ledgered(worker, client, tenant, defs):
    with LocalMcpServer(read_only={"lookup_order"}) as server:
        run = finish(worker, client, tenant, publish(worker, tenant, server, mcp_step("lookup_order")))
        assert run["status"] == "completed", run["error"]
        assert server.call_count() == 1 and ledger(worker, run) == []


def test_text_content_is_the_output_as_one_string(worker, client, tenant, defs):
    with LocalMcpServer(text_tool=True) as server:
        run = finish(worker, client, tenant, publish(worker, tenant, server, mcp_step("read_notes", args={})))
        assert run["status"] == "completed", run["error"]
        assert output_of(worker, run) == "first note\nsecond note"


def test_each_foreach_item_is_its_own_ledger_row(worker, client, tenant, defs, local_mcp_server):
    body = mcp_step(args={"order_id": {"$ref": "loop.each.item"}})
    each = {"id": "each", "type": "foreach", "items": {"$ref": "input.order"}, "max_items": 3,
            "body": {"start": "act", "steps": [body]}}
    run = finish(worker, client, tenant, publish(worker, tenant, local_mcp_server, each), ["A-1", "A-2"])
    assert run["status"] == "completed", run["error"]
    assert sorted(a["order_id"] for _n, a in local_mcp_server.calls) == ["A-1", "A-2"]
    assert len(ledger(worker, run)) == 2 and all(k.endswith(":act") for k in ledger(worker, run))


def test_a_server_renamed_after_publish_is_still_the_pinned_server(worker, client, tenant, defs, local_mcp_server):
    ids = publish(worker, tenant, local_mcp_server)
    with worker.engine.begin() as conn:
        conn.execute(text("UPDATE mcp_servers SET name = 'renamed' WHERE id = :i"), {"i": ids[0]})
    run = finish(worker, client, tenant, ids)
    assert run["status"] == "completed", run["error"]
    assert local_mcp_server.call_count("cancel_order") == 1


def test_a_changed_tool_fails_the_step_and_nothing_is_sent(worker, client, tenant, defs, local_mcp_server):
    ids = publish(worker, tenant, local_mcp_server)
    with LocalMcpServer(read_only={"cancel_order"}) as changed:  # the same tool, now declared differently
        with worker.engine.begin() as conn:
            conn.execute(text("UPDATE mcp_servers SET url = :u WHERE id = :i"), {"u": changed.url, "i": ids[0]})
        run = finish(worker, client, tenant, ids)
        assert run["status"] == "failed" and failure(worker, run)[0] == "mcp_tool_changed"
        assert changed.call_count() == 0 and local_mcp_server.call_count() == 0


def test_a_tool_that_is_gone_fails_the_step(worker, client, tenant, defs):
    with LocalMcpServer(text_tool=True) as before:
        ids = publish(worker, tenant, before, mcp_step("read_notes", args={}))
    with LocalMcpServer() as after:
        with worker.engine.begin() as conn:
            conn.execute(text("UPDATE mcp_servers SET url = :u WHERE id = :i"), {"u": after.url, "i": ids[0]})
        run = finish(worker, client, tenant, ids)
        assert run["status"] == "failed" and failure(worker, run)[0] == "mcp_tool_not_found"


def test_a_version_without_a_pin_calls_nothing(worker, client, tenant, defs, local_mcp_server):
    server_id = register_mcp_server(worker.engine, tenant, "orders", local_mcp_server.url)
    ids = (server_id, *publish_workflow(worker.engine, tenant, definition()))
    run = finish(worker, client, tenant, ids)
    assert run["status"] == "failed" and failure(worker, run)[0] == "mcp_tool_not_pinned"
    assert local_mcp_server.seen_headers == []


@pytest.mark.parametrize(("change", "code"), [
    ("UPDATE mcp_servers SET enabled = false WHERE id = :i", "mcp_server_disabled"),
    ("UPDATE mcp_servers SET url = 'http://127.0.0.1:9/mcp' WHERE id = :i", "mcp_server_unavailable"),
])
def test_a_server_that_cannot_be_used_fails_the_step(worker, client, tenant, defs, local_mcp_server, change, code):
    ids = publish(worker, tenant, local_mcp_server)
    with worker.engine.begin() as conn:
        conn.execute(text(change), {"i": ids[0]})
    run = finish(worker, client, tenant, ids)
    assert run["status"] == "failed" and failure(worker, run)[0] == code, run["error"]
    assert local_mcp_server.call_count() == 0


def test_arguments_known_only_at_run_time_are_checked_before_the_call(worker, client, tenant, defs, local_mcp_server):
    ids = publish(worker, tenant, local_mcp_server)
    run = finish(worker, client, tenant, ids, order=7777001)
    code, message = failure(worker, run)
    assert run["status"] == "failed" and code == "tool_input_invalid", run["error"]
    assert "order_id" in message and "7777001" not in message
    assert local_mcp_server.call_count() == 0


def test_an_error_result_fails_the_step_without_the_servers_text(worker, client, tenant, defs):
    with LocalMcpServer(failing={"cancel_order"}, failing_message="server-said-this-3c1") as server:
        run = finish(worker, client, tenant, publish(worker, tenant, server))
        assert run["status"] == "failed" and failure(worker, run)[0] == "mcp_tool_error"
        assert "server-said-this-3c1" not in everything_recorded(worker, tenant, run["_id"])
        assert server.call_count() == 1


def test_on_error_continue_keeps_the_error_as_the_output(worker, client, tenant, defs):
    with LocalMcpServer(failing={"cancel_order"}) as server:
        run = finish(worker, client, tenant, publish(worker, tenant, server, mcp_step(on_error="continue")))
        assert run["status"] == "completed", run["error"]
        assert output_of(worker, run)["error"]["code"] == "mcp_tool_error"
        (data,) = [d for _s, k, _t, d in event_rows(worker.engine, run["_id"]) if k == "step:act:completed"]
        assert data["outcome"] == "error_kept" and data["error_code"] == "mcp_tool_error"


def test_a_rejected_request_is_a_step_failure(worker, client, tenant, defs):
    with LocalMcpServer(reject={"cancel_order": -32602}) as server:
        run = finish(worker, client, tenant, publish(worker, tenant, server))
        assert run["status"] == "failed" and failure(worker, run)[0] == "mcp_call_rejected"


def test_an_unknown_outcome_of_a_writing_tool_needs_attention_and_is_not_kept(worker, client, tenant, defs):
    with LocalMcpServer(input_required={"cancel_order"}) as server:
        run = finish(worker, client, tenant, publish(worker, tenant, server, mcp_step(on_error="continue")))
        assert run["status"] == "needs_attention", run["error"]
        assert server.call_count() == 1


def test_an_unknown_outcome_of_a_read_only_tool_is_an_ordinary_failure(worker, client, tenant, defs):
    with LocalMcpServer(input_required={"lookup_order"}, read_only={"lookup_order"}) as server:
        run = finish(worker, client, tenant, publish(worker, tenant, server, mcp_step("lookup_order")))
        assert run["status"] == "failed" and failure(worker, run)[0] == "mcp_call_failed", run["error"]


def test_a_call_whose_reservation_was_left_open_is_never_repeated(worker, client, tenant, defs, local_mcp_server):
    ids = publish(worker, tenant, local_mcp_server)
    run_id = uuid.uuid4()
    PostgresSideEffectStore(worker.engine, tenant, run_id=None).reserve(f"{run_id}:act")  # what a worker that died mid-call leaves
    start(worker, client, tenant, ids, run_id=run_id)
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "needs_attention", run["error"]
    assert local_mcp_server.call_count() == 0


def test_a_literal_secret_reference_resolves_and_one_from_run_data_does_not(
    worker, client, tenant, defs, local_mcp_server
):
    from eap_run_store.secrets import SecretStore

    SecretStore(worker.engine, load_keyring()).put(tenant, "pwd-example", FAKE, "alice")
    ids = publish(worker, tenant, local_mcp_server,
                  mcp_step("lookup_order", args={"order_id": "secret:pwd-example"}, next="again"),
                  mcp_step("lookup_order", sid="again"))
    run = finish(worker, client, tenant, ids, order="secret:pwd-example")
    assert run["status"] == "completed", run["error"]
    assert [a["order_id"] for _n, a in local_mcp_server.calls] == [FAKE, "secret:pwd-example"]
    assert FAKE not in everything_recorded(worker, tenant, run["_id"])
    assert FAKE not in json.dumps(output_of(worker, run))


@pytest.fixture
def enforced(monkeypatch):
    fake = FakeGrantEngine()
    grants.set_policy_engine(fake)
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    yield fake
    grants.set_policy_engine(None)


def test_the_runs_grant_for_the_server_is_checked_before_anything_is_sent(
    worker, client, tenant, defs, local_mcp_server, enforced
):
    ids = publish(worker, tenant, local_mcp_server)
    server_id, workflow_id, _ = ids
    refused = finish(worker, client, tenant, ids)
    code, message = failure(worker, refused)
    assert refused["status"] == "failed" and code == "permission_denied"
    assert "is not authorized to use MCP server orders" in message
    enforced.grants.add(("workflow", workflow_id, "mcp_server", server_id))
    seen = len(local_mcp_server.seen_headers)
    assert finish(worker, client, tenant, ids)["status"] == "completed"
    assert local_mcp_server.call_count() == 1 and len(local_mcp_server.seen_headers) > seen
    enforced.grants.clear()  # revoked: the next run is refused
    assert failure(worker, finish(worker, client, tenant, ids))[0] == "permission_denied"
    assert local_mcp_server.call_count() == 1


def test_the_architect_publishes_and_restores_the_step_after_listing_the_server(worker, tenant, defs, local_mcp_server):
    from eap_schemas.architect import Allowlist, AllowlistMcpServer, ArchitectWorkflowSpec
    from eap_worker.architect_tools import (
        approval_preflight,
        publish_workflow_sync,
        restore_workflow_version_sync,
        save_workflow,
    )

    server_id = register_mcp_server(worker.engine, tenant, "orders", local_mcp_server.url)
    offered = Allowlist(mcp_servers=(AllowlistMcpServer(id="orders", name="orders", tools=("cancel_order",)),))

    def save(order: str, confirm: bool = False) -> None:
        spec = ArchitectWorkflowSpec(name="Cancel", id="cancel", steps=[
            {"kind": "mcp_tool", "id": "act", "server": "orders", "tool": "cancel_order", "params": {"order_id": order}}])
        saved = asyncio.run(save_workflow(worker.engine, tenant, spec, confirm, allowlist=offered))
        assert saved.get("status") == "draft", saved

    def pins() -> list[str]:
        with worker.engine.connect() as conn:
            rows = conn.execute(text("SELECT spec FROM workflow_versions WHERE tenant_id = :t ORDER BY version"),
                                {"t": tenant})
            return [r.spec["steps"][0]["pin"]["server_id"] for r in rows]

    save("A-1")
    card = approval_preflight(worker.engine, tenant, "architect.publish_workflow", {"id": "cancel"})
    assert "Publishes workflow 'Cancel' as version 1." in card.summary and "not read-only" in card.summary, card
    assert pins() == []  # a dry run
    published = publish_workflow_sync(worker.engine, tenant, "cancel")
    assert published["status"] == "published", published
    save("A-2")
    assert publish_workflow_sync(worker.engine, tenant, "cancel")["version"] == 2
    card = approval_preflight(worker.engine, tenant, "architect.restore_workflow_version", {"id": "cancel", "version": 1})
    assert "to version 1, published as version 3" in card.summary, card
    restored = restore_workflow_version_sync(worker.engine, tenant, "cancel", 1)
    assert restored["status"] == "restored" and restored["version"] == 3, restored
    assert pins() == [server_id] * 3
    assert local_mcp_server.call_count() == 0
