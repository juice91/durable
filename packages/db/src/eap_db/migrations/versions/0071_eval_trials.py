"""Eval trials: `eval_case_results.trial`.

Revision ID: 0071_eval_trials
Revises: 0070_operation_proposals
Create Date: 2026-12-15 12:00:00

An eval run can run each case several times. `trial` is the repetition (0 is the first, and every row that exists).
Compatible with the previous release: the column is not null with a server default of 0, so its inserts (which name no
`trial`) write trial 0, and its `ON CONFLICT ON CONSTRAINT eval_case_results_pkey` keeps its meaning because the new
primary key `(tenant_id, run_id, case_id, trial)` keeps the name `eval_case_results_pkey`. With one trial per case,
which is all the previous release makes, the key identifies the same rows as before. Downgrade drops `trial` and
restores the old key; it fails when a run holds more than one trial of a case.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0071_eval_trials"
down_revision: Union[str, Sequence[str], None] = "0070_operation_proposals"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "eval_case_results", sa.Column("trial", sa.SmallInteger(), server_default=sa.text("0"), nullable=False)
    )
    op.drop_constraint("eval_case_results_pkey", "eval_case_results", type_="primary")
    op.create_primary_key("eval_case_results_pkey", "eval_case_results", ["tenant_id", "run_id", "case_id", "trial"])


def downgrade() -> None:
    op.drop_constraint("eval_case_results_pkey", "eval_case_results", type_="primary")
    op.create_primary_key("eval_case_results_pkey", "eval_case_results", ["tenant_id", "run_id", "case_id"])
    op.drop_column("eval_case_results", "trial")
