"""Sub-workflow publishing over a REAL OpenFGA: `run` on the child (a runner grant) and the child's secret granted to
the parent. Needs Postgres and an OpenFGA, as test_iam_access_openfga_real.py (skipped otherwise)."""

from __future__ import annotations

from .run_helpers import requires_pg
from .test_agent_grants_api import _secret, _workflow
from .test_iam_access_openfga_real import IAM, PEOPLE, _env, server  # noqa: F401 - fixtures
from .test_iam_access_openfga_real import world  # noqa: F401
from .test_agent_grants_api import world as _grants_world  # noqa: F401
from .test_iam_p2b_wave1 import API, World
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401
from .test_sub_workflow_authz import calls, make, publish

pytestmark = requires_pg


def test_run_on_the_child_and_the_parents_grants(world: World):  # noqa: F811
    _secret(world)
    child = _workflow(world, user="ann")  # an http.request step naming secret:crm_token
    assert publish(world, child, "ann").status_code == 201
    parent = make(world, calls(child), "ann")

    # vic is a tenant viewer: an editor grant on the parent alone does not let them publish a step that runs the child.
    made = world.client.post(
        f"{IAM}/access/workflow/{parent}/grants", json={"relation": "editor", "member_id": PEOPLE["vic"][0]},
        headers=world.h("ann"),
    )
    assert made.status_code == 200, made.text
    refused = publish(world, parent, "vic")
    assert refused.status_code == 403, refused.text

    granted = world.client.post(
        f"{IAM}/access/workflow/{child}/grants", json={"relation": "runner", "member_id": PEOPLE["vic"][0]},
        headers=world.h("ann"),
    )
    assert granted.status_code == 200, granted.text
    needs_admin = publish(world, parent, "vic")  # the child's secret is new for the parent
    assert needs_admin.status_code == 403 and "secret `crm_token`" in needs_admin.json()["detail"], needs_admin.text
    assert publish(world, parent, "ann").status_code == 201

    for workflow_id in (parent, child):  # what the worker reads at run start (`used_by`), for parent and child
        listed = world.client.get(f"{API}/workflows/{workflow_id}/access", headers=world.h("ann")).json()
        assert [g["name"] for g in listed["grants"]] == ["crm_token"], workflow_id
