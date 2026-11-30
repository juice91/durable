"""Workflows as tools over a REAL OpenFGA: publishing an agent needs `run` on the workflow (a runner grant). Needs
Postgres and an OpenFGA, as test_iam_access_openfga_real.py (skipped otherwise)."""

from __future__ import annotations

from .run_helpers import requires_pg
from .test_iam_access_openfga_real import IAM, PEOPLE, _env, server  # noqa: F401 - fixtures
from .test_iam_access_openfga_real import world  # noqa: F401
from .test_agent_grants_api import world as _grants_world  # noqa: F401
from .test_iam_p2b_wave1 import API, World
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401
from .test_workflow_tools_publish import _agent, _publish, _wf_spec, _workflow

pytestmark = requires_pg


def test_publishing_an_agent_with_a_workflow_tool_needs_run_on_it(world: World):  # noqa: F811
    wf = _workflow(world.client, world.h("ann"), _wf_spec())
    agent_id = _agent(world.client, world.h("ann"), {"workflow_id": wf})
    granted = world.client.post(
        f"{IAM}/access/agent/{agent_id}/grants", json={"relation": "editor", "member_id": PEOPLE["vic"][0]},
        headers=world.h("ann"),
    )
    assert granted.status_code == 200, granted.text
    refused = _publish(world.client, world.h("vic"), agent_id)  # vic is a viewer: reads the workflow, cannot run it
    assert refused.status_code == 403, refused.text
    assert world.client.get(f"{API}/agents/{agent_id}/versions", headers=world.h("ann")).json() == []

    runner = world.client.post(
        f"{IAM}/access/workflow/{wf}/grants", json={"relation": "runner", "member_id": PEOPLE["vic"][0]},
        headers=world.h("ann"),
    )
    assert runner.status_code == 200, runner.text
    assert _publish(world.client, world.h("vic"), agent_id).status_code == 201
