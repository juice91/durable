"""A migration the previous release cannot run beside must say so (packages/db/README.md, "Compatible migrations")."""

from __future__ import annotations

from pathlib import Path

import pytest

from eap_db.compatibility import BASELINE, VERSIONS_DIR, contract_reason, incompatible_operations, problems


def _migration(upgrade: str, extra: str = "", downgrade: str = "pass") -> str:
    body = "\n".join(f"    {line}" for line in upgrade.splitlines())
    return f'''"""A migration that mentions DROP TABLE only in words."""
import sqlalchemy as sa
from alembic import op
{extra}
def upgrade() -> None:
{body}

def downgrade() -> None:
    {downgrade}
'''


def test_the_migrations_of_this_tree_are_compatible_or_declared() -> None:
    assert problems() == []


@pytest.mark.parametrize(
    "upgrade",
    [
        'op.drop_table("runs")',
        'op.drop_column("runs", "kind")',
        'op.rename_table("runs", "executions")',
        'with op.batch_alter_table("runs") as batch:\n    batch.drop_column("kind")',
        'op.alter_column("runs", "kind", new_column_name="type")',
        'op.alter_column("runs", "kind", type_=sa.Integer())',
        'op.alter_column("runs", "kind", nullable=False)',
        'op.add_column("runs", sa.Column("owner", sa.String(), nullable=False))',
        'op.create_unique_constraint("uq", "runs", ["kind"])',
        'op.create_check_constraint("ck", "runs", "kind <> \'\'")',
        'op.create_foreign_key("fk", "runs", "agents", ["agent_id"], ["id"])',
        'op.create_index("ix", "runs", ["kind"], unique=True)',
        'op.execute("ALTER TABLE runs DROP COLUMN kind")',
        'op.execute("ALTER TABLE runs ALTER COLUMN kind SET NOT NULL")',
        'op.execute(f"ALTER TABLE {1} RENAME TO executions")',
        'op.execute("""\n    DROP FUNCTION eap_acquire_lease\n""")',
    ],
)
def test_an_operation_the_previous_release_may_not_survive_is_found(upgrade: str) -> None:
    assert incompatible_operations(_migration(upgrade)), upgrade


@pytest.mark.parametrize(
    "upgrade",
    [
        'op.add_column("runs", sa.Column("owner", sa.String(), nullable=True))',
        'op.add_column("runs", sa.Column("owner", sa.String(), nullable=False, server_default=""))',
        'op.alter_column("runs", "kind", nullable=True)',
        'op.alter_column("runs", "kind", server_default="agent")',
        'op.create_table("t", sa.Column("id", sa.Uuid(), nullable=False))\nop.create_index("ix", "t", ["id"], unique=True)',
        'op.create_table("t")\nop.create_check_constraint("ck", "t", "true")',
        'op.create_index("ix", "runs", ["kind"])',
        'op.drop_index("ix", "runs")',
        'op.drop_constraint("uq", "runs")',
        'op.execute("UPDATE runs SET kind = \'agent\' WHERE kind IS NULL")',
    ],
)
def test_an_addition_or_relaxation_needs_no_declaration(upgrade: str) -> None:
    assert incompatible_operations(_migration(upgrade, downgrade='op.drop_table("runs")')) == [], upgrade


def test_a_helper_beside_upgrade_counts() -> None:
    source = _migration("_remove()", extra='\ndef _remove() -> None:\n    op.drop_table("runs")\n')
    assert incompatible_operations(source)


def test_only_new_undeclared_migrations_are_problems(tmp_path: Path) -> None:
    removal = _migration('op.drop_table("runs")')
    (tmp_path / f"{BASELINE:04d}_old.py").write_text(removal)
    (tmp_path / "9001_undeclared.py").write_text(removal)
    (tmp_path / "9002_declared.py").write_text(_migration('op.drop_table("runs")', extra='CONTRACT = "unused since 9000"'))
    (tmp_path / "9003_blank.py").write_text(_migration("pass", extra='CONTRACT = " "'))
    (tmp_path / "9004_expand.py").write_text(_migration('op.create_table("t")'))

    found = problems(tmp_path)

    assert [line.split(":")[0] for line in found] == ["9001_undeclared.py", "9003_blank.py"]
    assert "drop_table" in found[0]
    assert contract_reason((tmp_path / "9002_declared.py").read_text()) == "unused since 9000"


def test_the_baseline_is_not_moved_past_an_existing_migration() -> None:
    numbered = [int(p.stem[:4]) for p in VERSIONS_DIR.glob("[0-9]*.py")]
    assert BASELINE <= max(numbered)
