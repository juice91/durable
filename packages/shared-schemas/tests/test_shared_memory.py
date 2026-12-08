"""`memory.shared`: the agent spec's attachment of shared memory stores (docs/memory/shared-memory.md)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from eap_schemas import AgentSpec, canonical_spec_hash
from eap_schemas.memory import MAX_SHARED_MEMORY_STORES, MemoryConfig, SharedMemoryRef
from eap_schemas.permissions import grant_uses
from eap_schemas.tools import RESERVED_TOOL_NAMES, SHARED_MEMORY_TOOL_NAMES

BASE = {"name": "a", "instructions": "i", "model": {"provider": "test", "name": "echo"}}


def _spec(**memory):
    return AgentSpec.model_validate({**BASE, "memory": memory})


def test_ref_defaults_to_read_and_canonicalises_the_id():
    store = uuid4()
    ref = SharedMemoryRef(store_id=str(store).upper())
    assert (ref.store_id, ref.mode) == (str(store), "read")


@pytest.mark.parametrize("bad", [{"store_id": "not-a-uuid"}, {"store_id": str(uuid4()), "mode": "write"},
                                 {"store_id": str(uuid4()), "name": "x"}])
def test_ref_refuses_a_bad_id_mode_or_field(bad):
    with pytest.raises(ValidationError):
        SharedMemoryRef.model_validate(bad)


def test_refs_round_trip_through_the_spec():
    refs = [{"store_id": str(uuid4()), "mode": "read"}, {"store_id": str(uuid4()), "mode": "read_write"}]
    spec = _spec(shared=refs)
    assert spec.model_dump(mode="json")["memory"] == {"shared": refs}
    assert AgentSpec.model_validate(spec.model_dump(mode="json")) == spec


def test_a_spec_without_stores_keeps_its_stored_json_and_hash():
    plain = _spec()
    assert MemoryConfig(shared=()).model_dump(mode="json") == {}
    assert canonical_spec_hash(_spec(shared=[])) == canonical_spec_hash(plain)


def test_a_store_is_attached_once_and_the_list_is_small():
    store = str(uuid4())
    with pytest.raises(ValidationError, match="more than once"):
        _spec(shared=[{"store_id": store}, {"store_id": store.upper(), "mode": "read_write"}])
    with pytest.raises(ValidationError):
        _spec(shared=[{"store_id": str(uuid4())} for _ in range(MAX_SHARED_MEMORY_STORES + 1)])


def test_tool_names_are_reserved_for_an_agent_that_attaches_stores():
    assert SHARED_MEMORY_TOOL_NAMES <= RESERVED_TOOL_NAMES
    name = sorted(SHARED_MEMORY_TOOL_NAMES)[0]
    with pytest.raises(ValidationError, match="reserved"):
        AgentSpec.model_validate({**BASE, "tools": [name], "memory": {"shared": [{"store_id": str(uuid4())}]}})


def test_the_attached_stores_are_what_publishing_must_grant():
    a, b = str(uuid4()), str(uuid4())
    uses = grant_uses(_spec(shared=[{"store_id": a}, {"store_id": b, "mode": "read_write"}]).model_dump(mode="json"), "agent")
    assert uses.memory_stores == tuple(sorted([(a, "read"), (b, "read_write")]))
    assert uses and not uses.secrets and not uses.mcp_servers
    assert grant_uses(_spec().model_dump(mode="json"), "agent").memory_stores == ()
