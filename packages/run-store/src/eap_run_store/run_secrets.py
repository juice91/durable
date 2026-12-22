"""The names of the tenant secrets a run has used (`runs.secret_names`, 0072_run_secret_names): names only, never a
value. They are kept on the root of the run tree, the highest run reached through agent and workflow parents, so a
workflow and the runs it starts share them; a run below any other kind of parent (an eval's case run) is its own root."""

from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import Text, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.engine import Engine

# `up`: the run and its agent or workflow ancestors. The depth bound only stops a corrupted parent cycle.
_ROOT = """
WITH RECURSIVE up AS (
    SELECT id, parent_run_id, secret_names, 0 AS depth FROM runs WHERE id = :r AND tenant_id = :t
    UNION ALL
    SELECT p.id, p.parent_run_id, p.secret_names, up.depth + 1
      FROM up JOIN runs p ON p.id = up.parent_run_id AND p.tenant_id = :t
     WHERE p.kind IN ('agent', 'workflow') AND up.depth < 32
), root AS (SELECT id, secret_names FROM up ORDER BY depth DESC LIMIT 1)
"""


def secret_names(engine: Engine, tenant_id: str, run_id: UUID) -> list[str]:
    """The names used so far in the run's tree; empty for an unknown run or another tenant's."""
    with engine.connect() as conn:
        found = conn.execute(
            text(_ROOT + "SELECT secret_names FROM root"), {"r": str(run_id), "t": tenant_id}
        ).scalar_one_or_none()
    return list(found or ())


def add_secret_names(engine: Engine, tenant_id: str, run_id: UUID, names: Iterable[str]) -> None:
    """Record `names` for the run's tree; nothing is written when all are there."""
    statement = text(
        _ROOT + "UPDATE runs SET secret_names = ARRAY(SELECT DISTINCT n FROM unnest("
        "coalesce(runs.secret_names, '{}') || :names) AS n ORDER BY n)"
        " FROM root WHERE runs.id = root.id AND runs.tenant_id = :t"
        " AND NOT coalesce(runs.secret_names, '{}') @> :names"
    ).bindparams(bindparam("names", type_=ARRAY(Text)))
    with engine.begin() as conn:
        conn.execute(statement, {"r": str(run_id), "t": tenant_id, "names": sorted(set(names))})


__all__ = ["add_secret_names", "secret_names"]
