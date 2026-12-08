"""Resources made outside a create route are linked in the policy engine too (docs/iam.md, "Who links a new resource"):
personal API keys, and the built-in agents the platform seeds. The real `OpenFgaPolicy` over `ModelServer`."""

from __future__ import annotations

import asyncio

import pytest
from eap_db.testing import delete_tenant_rows
from eap_iam import PolicyUnavailable, Principal, ResourceRef, SignInDeclaration
from eap_run_store import ApiKeyStore

from eap_api.services import architect as architect_service
from eap_api.services.authz import AuthzService
from eap_api.services.personal_api_keys import PersonalApiKeyService

from .iam_model_engine import AllowAll
from .test_iam_p2b_wave1 import API, World  # noqa: F401
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401


@pytest.fixture
def world(_wave1_world):  # noqa: F811
    yield _wave1_world
    with _wave1_world.app.state.database_engine.begin() as conn:
        delete_tenant_rows(conn, _wave1_world.tenant, "api_keys")


def eve(world: World) -> Principal:
    return Principal(
        tenant_id=world.tenant, kind="user", subject="eve", provider="zitadel", roles=frozenset({"editor"}),
        sign_in=SignInDeclaration(personal_api_keys=True),
    )


def tuples_of(world: World, obj: str) -> set[tuple[str, str]]:
    return {(user, relation) for user, relation, o in world.server.tuples if o == obj}


def create_key(world: World, engine: object):
    service = PersonalApiKeyService(ApiKeyStore(world.app.state.database_engine), None, AuthzService(engine))
    return asyncio.run(service.create(eve(world), name="phone", scopes=["mcp"], expires_at=None))


def test_a_personal_key_is_linked_and_owned_by_its_person(world: World):
    key_id = create_key(world, world.engine).record.id
    assert tuples_of(world, f"api_key:{world.tenant}/{key_id}") == {
        (f"tenant:{world.tenant}", "tenant"), ("user:eve", "owner"),
    }
    listed = world.client.get(f"{API}/api-keys", headers=world.h("ann"))
    assert listed.status_code == 200 and key_id in {k["id"] for k in listed.json()["items"]}, listed.text


def test_a_personal_key_survives_an_engine_that_cannot_be_told(world: World, caplog):
    class CannotWrite(AllowAll):
        async def register_resource(self, resource: ResourceRef, creator=None, parent=None) -> None:
            raise PolicyUnavailable("openfga POST write -> HTTP 503")

    created = create_key(world, CannotWrite())
    assert created.key  # shown once: it must reach the person
    assert ApiKeyStore(world.app.state.database_engine).get(world.tenant, created.record.id) is not None
    assert "policy register failed" in caplog.text and created.key not in caplog.text


def test_the_seeded_built_in_agents_are_linked_and_nobody_owns_them(world: World, monkeypatch):
    monkeypatch.setattr(architect_service, "seed_model", lambda: "test:echo")
    world.use(world.engine)
    seeded = world.client.post(f"{API}/architect", headers=world.h("eve"))
    assert seeded.status_code in (200, 201), seeded.text
    ids = [seeded.json()[k] for k in ("architect_agent_id", "drafter_agent_id", "workflow_drafter_agent_id")]
    for agent_id in ids:
        assert tuples_of(world, f"agent:{world.tenant}/{agent_id}") == {(f"tenant:{world.tenant}", "tenant")}


def test_the_agents_a_start_seeds_are_linked(world: World):
    asyncio.run(architect_service.link_seeded(AuthzService(world.engine), [(world.tenant, "a1")]))
    assert tuples_of(world, f"agent:{world.tenant}/a1") == {(f"tenant:{world.tenant}", "tenant")}
