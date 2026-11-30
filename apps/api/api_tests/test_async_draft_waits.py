"""Waiting for a drafter run holds neither a worker thread nor a database connection.

The launcher below leaves every run queued; the test finishes them only after all of them are waiting at
once. With more waits than anyio's default thread limiter has tokens (40), a wait that polled inside a
worker thread could never let them all start."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import anyio.to_thread
import httpx2
import pytest
from sqlalchemy import text

from eap_api.app import create_app
from eap_api.launcher import get_run_launcher
from eap_api.services import architect as architect_service
from eap_run_store import RunStore

from .conftest import get_auth_header
from .mcp_control_helpers import world  # noqa: F401 - fixture
from .run_helpers import PG_URL, cleanup_tenant, hard_timeout, requires_pg

pytestmark = requires_pg
API = "/api/v1"
MORE_THAN_THE_THREADS = 56  # anyio's default limiter has 40 tokens

AGENT_ANSWER = {"name": "Helper", "instructions": "Help."}
WORKFLOW_ANSWER = {
    "name": "Flow", "steps": [{"id": "now", "kind": "tool", "tool": "clock.now"}],
}
SUGGESTION_ANSWER: dict[str, Any] = {"suggestions": []}
EXPLANATION_ANSWER = {"summary": "Writes a post.", "inputs": [], "outcomes": [], "steps": []}


class HeldLauncher:
    """Records every launched run and finishes none until `finish_all`."""

    def __init__(self, store: RunStore) -> None:
        self.store = store
        self.held: list[tuple[str, uuid.UUID]] = []

    def launch(self, *, run_id, tenant_id, agent_id, version, spec_json, input_text, traceparent=None) -> None:
        self.held.append((tenant_id, run_id))

    def finish_all(self, answer: dict[str, Any]) -> None:
        for tenant_id, run_id in self.held:
            self.store.finish_with_end(tenant_id, run_id, "completed", output=json.dumps(answer), output_format="json")


@pytest.fixture(autouse=True)
def _no_hang():
    with hard_timeout(180):
        yield


@pytest.fixture
def held(monkeypatch):
    # The product's 60 s is not under test, and a loaded runner must not turn a slow start into a 504.
    monkeypatch.setattr(architect_service, "DRAFT_TIMEOUT_S", 150.0)
    # Polls further apart than in the product, so a loaded runner still shows the pauses between them.
    monkeypatch.setattr(architect_service, "DRAFT_POLL_S", 2.0)
    app = create_app(database_url=PG_URL)
    launcher = HeldLauncher(RunStore(app.state.database_engine))
    app.dependency_overrides[get_run_launcher] = lambda: launcher
    tenant = f"t{uuid.uuid4().hex[:10]}"
    yield app, launcher, tenant
    engine = app.state.database_engine
    cleanup_tenant(engine, tenant)
    with engine.begin() as conn:
        for table in ("workflow_versions", "workflows"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant})
    engine.dispose()


async def _until(condition, what: str, seconds: float = 90.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not condition():
        assert loop.time() < end, f"timed out waiting until {what}"
        await asyncio.sleep(0.05)


def _mostly_idle(app) -> bool:
    """Only the odd poll holds a thread or a connection: far fewer than there are waiting calls."""
    limiter = anyio.to_thread.current_default_thread_limiter()
    return max(limiter.borrowed_tokens, app.state.database_engine.pool.checkedout()) <= MORE_THAN_THE_THREADS // 8


async def _make_agent(client, headers) -> str:
    spec = {"name": "Support", "instructions": "Answer.", "model": {"provider": "test", "name": "echo"}}
    created = await client.post(f"{API}/agents", json={"spec": spec}, headers=headers)
    assert created.status_code == 201, created.text
    agent_id = created.json()["id"]
    assert (await client.post(f"{API}/agents/{agent_id}/versions", headers=headers)).status_code == 201
    return agent_id


async def _draft(client, headers):
    return f"{API}/architect/draft", lambda n: {"description": f"helper {n}"}


async def _draft_workflow(client, headers):
    return f"{API}/architect/draft-workflow", lambda n: {"description": f"flow {n}"}


async def _suggestions(client, headers):
    agent_id = await _make_agent(client, headers)
    return f"{API}/agents/{agent_id}/scorer-suggestions", lambda n: {"include_runs": False}


async def _explanation(client, headers):
    agent_id = await _make_agent(client, headers)
    spec = {
        "name": "Post", "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "start": "write", "steps": [{"id": "write", "type": "agent", "agent_id": agent_id, "input": {}}],
    }
    created = await client.post(f"{API}/workflows", json={"spec": spec}, headers=headers)
    assert created.status_code == 201, created.text
    workflow_id = created.json()["id"]
    assert (await client.post(f"{API}/workflows/{workflow_id}/versions", headers=headers)).status_code == 201
    return f"{API}/workflows/{workflow_id}/explanation", lambda n: {"refresh": True}


@pytest.mark.parametrize(
    ("prepare", "answer"),
    [
        (_draft, AGENT_ANSWER),
        (_draft_workflow, WORKFLOW_ANSWER),
        (_suggestions, SUGGESTION_ANSWER),
        (_explanation, EXPLANATION_ANSWER),
    ],
    ids=["draft", "draft-workflow", "scorer-suggestions", "workflow-explanation"],
)
def test_more_drafter_waits_than_threads_run_at_once_and_all_complete(held, prepare, answer):
    app, launcher, tenant = held
    headers = get_auth_header(tenant, "alice")

    async def scenario() -> list[Any]:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1", timeout=170) as client:
            assert (await client.post(f"{API}/architect", headers=headers)).status_code == 201
            path, body = await prepare(client, headers)
            calls = [
                asyncio.create_task(client.post(path, headers=headers, json=body(n)))
                for n in range(MORE_THAN_THE_THREADS)
            ]
            try:
                await _until(lambda: len(launcher.held) == MORE_THAN_THE_THREADS, "every drafter run is launched")
                # All of them wait now. Between polls they hold nothing, and a sync route still answers.
                await _until(lambda: _mostly_idle(app), "the waits hold no thread and no connection", 60)
                assert (await client.get(f"{API}/architect", headers=headers)).status_code == 200
                assert not any(call.done() for call in calls)
                launcher.finish_all(answer)
                return await asyncio.gather(*calls)
            finally:
                for call in calls:
                    call.cancel()

    responses = asyncio.run(scenario())
    failed = [r.text for r in responses if r.status_code != 200]
    assert not failed, failed[:3]
    assert len({run_id for _, run_id in launcher.held}) == MORE_THAN_THE_THREADS


def test_more_mcp_scorer_suggest_calls_than_threads_wait_at_once(world, monkeypatch):  # noqa: F811
    """`scorer.suggest` is the one control tool that waits for a drafter run."""
    monkeypatch.setattr(architect_service, "DRAFT_TIMEOUT_S", 150.0)
    monkeypatch.setenv("EAP_MCP_MAX_CONCURRENT_PER_KEY", str(MORE_THAN_THE_THREADS))
    launcher = HeldLauncher(RunStore(world.app.state.database_engine))
    world.app.dependency_overrides[get_run_launcher] = lambda: launcher
    _, headers = world.tenant_of()
    key = world.make_key(headers, scopes=["agui:run", "manage"])
    agent_id = world.publish_agent(headers)

    async def scenario() -> list[Any]:
        async def one() -> Any:
            async with world.session(key) as session:
                return await session.call_tool(
                    "scorer.suggest", {"agent_id": agent_id, "include_runs": False}, raise_on_error=False
                )

        calls = [asyncio.create_task(one()) for _ in range(MORE_THAN_THE_THREADS)]
        try:
            await _until(lambda: len(launcher.held) == MORE_THAN_THE_THREADS, "every suggester run is launched")
            launcher.finish_all(SUGGESTION_ANSWER)
            return await asyncio.gather(*calls)
        finally:
            for call in calls:
                call.cancel()

    results = asyncio.run(scenario())
    failed = [r.structured_content for r in results if r.is_error]
    assert not failed, failed[:3]


def test_more_mcp_run_waits_than_threads_wait_at_once(world, monkeypatch):  # noqa: F811
    """`workflow.run.wait` (up to 300 s) polls between async sleeps: waiting calls leave the threads free."""
    from eap_api.mcp_control import helpers

    monkeypatch.setenv("EAP_MCP_MAX_CONCURRENT_PER_KEY", str(MORE_THAN_THE_THREADS))
    _, headers = world.tenant_of()
    key = world.make_key(headers, scopes=["agui:run", "manage"])
    workflow_id = world.publish_workflow(headers, world.publish_agent(headers))
    with world.rest() as rest:
        started = rest.post(f"/workflows/{workflow_id}/runs", headers=headers, json={"input": {"q": "x"}})
    assert started.status_code in (200, 201, 202), started.text
    run_id = started.json().get("run_id") or started.json()["id"]

    polls: dict[int, int] = {}
    read = helpers.tenant_run

    async def counted(ctx, wanted, *, kind=None):
        run = await read(ctx, wanted, kind=kind)
        polls[id(asyncio.current_task())] = polls.get(id(asyncio.current_task()), 0) + 1
        return run

    monkeypatch.setattr(helpers, "tenant_run", counted)

    async def scenario() -> list[Any]:
        async def one() -> Any:
            async with world.session(key) as session:
                return await session.call_tool(
                    "workflow.run.wait", {"run_id": run_id, "timeout_seconds": 120}, raise_on_error=False
                )

        calls = [asyncio.create_task(one()) for _ in range(MORE_THAN_THE_THREADS)]
        try:
            # Every call has read the run twice, so all of them are inside the wait loop at once.
            await _until(
                lambda: sum(1 for n in polls.values() if n >= 3) >= MORE_THAN_THE_THREADS, "every call is waiting"
            )
            async with httpx2.AsyncClient(base_url=world.base, timeout=30) as client:
                assert (await client.get(f"{API}/architect", headers=headers)).status_code == 200
            assert not any(call.done() for call in calls)
            store = RunStore(world.app.state.database_engine)
            tenant = headers["Authorization"].split(":")[1]
            store.finish_with_end(tenant, uuid.UUID(run_id), "completed", output="done")
            return await asyncio.gather(*calls)
        finally:
            for call in calls:
                call.cancel()

    results = asyncio.run(scenario())
    failed = [r.structured_content for r in results if r.is_error]
    assert not failed, failed[:3]
