"""A delete through the API removes the resource's tuples itself and settles what the database recorded for the
delivery tick (docs/iam.md, "Who links a new resource"): a late unlink must not reach a resource made again under the
same name. When the engine cannot be told, the rows stay for the tick."""

from __future__ import annotations

from eap_iam import PolicyUnavailable, ResourceRef
from sqlalchemy import text

from .iam_model_engine import AllowAll
from .run_helpers import requires_pg
from .test_iam_p2b_wave1 import API, World  # noqa: F401
from .test_iam_p2b_wave1 import world  # noqa: F401

pytestmark = requires_pg


def add_secret(world: World, name: str) -> None:  # noqa: F811
    with world.app.state.database_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO tenant_secrets (tenant_id, name, ciphertext, key_id, created_by) VALUES (:t, :n, :c, 'k', 'x')"),
            {"t": world.tenant, "n": name, "c": b"x"},
        )


def pending(world: World, name: str) -> list[str]:  # noqa: F811
    with world.app.state.database_engine.connect() as conn:
        return list(conn.execute(
            text("SELECT op FROM authz_link_outbox WHERE tenant_id = :t AND kind = 'secret' AND resource_id = :n"
                 " ORDER BY id"), {"t": world.tenant, "n": name}).scalars())


def test_a_delete_the_engine_was_told_about_leaves_nothing_to_deliver(world: World):  # noqa: F811
    world.use(AllowAll())
    add_secret(world, "token")
    assert pending(world, "token") == ["link"]
    assert world.client.delete(f"{API}/secrets/token", headers=world.h("ann")).status_code == 204
    assert pending(world, "token") == []


def test_a_delete_the_engine_missed_stays_for_the_tick(world: World):  # noqa: F811
    class CannotDelete(AllowAll):
        async def unregister_resource(self, resource: ResourceRef) -> None:
            raise PolicyUnavailable("openfga POST write -> HTTP 503")

    world.use(CannotDelete())
    add_secret(world, "token")
    assert world.client.delete(f"{API}/secrets/token", headers=world.h("ann")).status_code == 503
    assert pending(world, "token") == ["link", "unlink"]
