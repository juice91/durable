"""More run starts at once than the API's connection pool holds: every one is accepted.

A start locks its agent on the request's connection; if recording the run then needed a second connection from the
same pool, this many starts would each hold one and wait for another until the pool times out."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .run_helpers import requires_pg
from .test_evals_api import AGENT_SPEC, _agent
from .test_workflow_runs_api import api, fake, publish_demo  # noqa: F401 - fixtures

pytestmark = requires_pg
API = "/api/v1"


def _concurrently(app, call: Callable[[int], Any]) -> list[Any]:
    pool = app.state.database_engine.pool
    starts = 2 * (pool.size() + pool._max_overflow)  # twice what the pool can hand out
    with ThreadPoolExecutor(max_workers=starts) as threads:
        return list(threads.map(call, range(starts)))


def _statuses(responses) -> set[int]:
    return {r.status_code for r in responses}


def test_concurrent_agent_run_starts(api, fake):  # noqa: F811
    client, app, tenant_of = api
    _, headers = tenant_of()
    agent_id = _agent(client, headers, AGENT_SPEC)
    responses = _concurrently(app, lambda n: client.post(
        f"{API}/agents/{agent_id}/runs", json={"run_id": str(uuid.uuid4()), "input": f"q{n}"}, headers=headers
    ))
    assert _statuses(responses) == {201}, [r.text for r in responses if r.status_code != 201][:3]
    assert len(fake.calls) == len(responses)


def test_concurrent_workflow_run_starts(api, fake):  # noqa: F811
    client, app, tenant_of = api
    _, headers = tenant_of()
    workflow_id = publish_demo(client, headers)
    responses = _concurrently(app, lambda n: client.post(
        f"{API}/workflows/{workflow_id}/runs", json={"run_id": str(uuid.uuid4()), "input": {"q": f"{n}"}},
        headers=headers,
    ))
    assert _statuses(responses) == {202}, [r.text for r in responses if r.status_code != 202][:3]
    assert len(fake.calls) == len(responses)


def test_concurrent_conversation_turn_starts(api, fake):  # noqa: F811
    client, app, tenant_of = api
    _, headers = tenant_of()
    agent_id = _agent(client, headers, AGENT_SPEC)
    pool = app.state.database_engine.pool
    conversations = []
    for _ in range(2 * (pool.size() + pool._max_overflow)):
        made = client.post(f"{API}/agents/{agent_id}/conversations", json={}, headers=headers)
        assert made.status_code == 201, made.text
        conversations.append(made.json()["id"])
    responses = _concurrently(app, lambda n: client.post(
        f"{API}/conversations/{conversations[n]}/runs", json={"run_id": str(uuid.uuid4()), "input": "hi"},
        headers=headers,
    ))
    assert _statuses(responses) == {201}, [r.text for r in responses if r.status_code != 201][:3]
