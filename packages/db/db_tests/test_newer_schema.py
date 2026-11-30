"""A worker of an older release may start on a database a later release migrated, and on nothing else."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text

from eap_db import SchemaNotAtHead, head_revisions, require_schema_at_head, schema_is_ahead
from eap_db.testing import create_migrated_schema, drop_schema

from .test_migrations import _base_url, requires_schema

LATER = "9999_from_a_later_release"


@pytest.fixture
def stamped():
    """A migrated schema of its own, and a way to replace its revision."""
    base = _base_url()
    schema = f"eap_test_newer_{uuid.uuid4().hex[:8]}"
    engine = create_engine(create_migrated_schema(base, schema))

    def stamp(revision: str) -> None:
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": revision})

    try:
        yield stamp, engine
    finally:
        engine.dispose()
        drop_schema(base, schema)


def test_only_revisions_this_build_does_not_have_are_ahead() -> None:
    (head,) = head_revisions()
    assert schema_is_ahead({LATER})
    assert not schema_is_ahead({head}) and not schema_is_ahead({"0001"}) and not schema_is_ahead(set())


@requires_schema
def test_a_later_schema_is_served_only_when_asked_for(stamped) -> None:
    stamp, engine = stamped
    stamp(LATER)
    with pytest.raises(SchemaNotAtHead):
        require_schema_at_head(engine)
    require_schema_at_head(engine, allow_newer=True)


@requires_schema
def test_an_earlier_schema_is_refused_either_way(stamped) -> None:
    stamp, engine = stamped
    stamp("0046_shared_limits")
    with pytest.raises(SchemaNotAtHead):
        require_schema_at_head(engine, allow_newer=True)
