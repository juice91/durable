"""RunOptions and the `runs` table: a new column cannot be added without deciding whether it is a run option (DB-free)."""

from __future__ import annotations

import dataclasses

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.sql.elements import Null

from eap_run_store.run_options import NOT_OPTIONS, OPTION_COLUMNS, from_columns, option_columns, to_columns
from eap_run_store.store import RunModel
from eap_schemas.run_options import RunOptions, inherited_fields, option

ALL_SET = RunOptions(
    request_context={"customer": "Ada"},
    client_context=[{"description": "cart", "value": "3 items"}],
    model_settings={"temperature": 0.2},
    draft_spec={"name": "draft"},
    model_id="test:echo",
    model_overridden=True,
    client_tools=[{"name": "weather"}],
    client_tool_results=[{"tool_call_id": "c1"}],
    pause_after_each_step=True,
)


def _columns() -> set[str]:
    return {column.key for column in sa_inspect(RunModel).columns}


def test_every_option_is_a_runs_column():
    assert set(OPTION_COLUMNS) <= _columns()
    assert set(OPTION_COLUMNS) == {f.name for f in dataclasses.fields(RunOptions)}


def test_every_runs_column_is_an_option_or_says_why_not():
    undecided = _columns() - set(OPTION_COLUMNS) - set(NOT_OPTIONS)
    assert not undecided, (
        f"runs column(s) {sorted(undecided)}: add a field to eap_schemas.run_options.RunOptions (with its inherit flag), "
        "or list the column in eap_run_store.run_options.NOT_OPTIONS with the reason it is not an option"
    )
    assert not set(NOT_OPTIONS) - _columns(), "NOT_OPTIONS names a column that is gone"
    assert not set(NOT_OPTIONS) & set(OPTION_COLUMNS)
    assert all(reason.strip() for reason in NOT_OPTIONS.values())


def test_every_field_declares_whether_a_child_inherits_it():
    for f in dataclasses.fields(RunOptions):
        assert isinstance(f.metadata.get("inherit"), bool), f.name


def test_the_options_round_trip_through_the_columns():
    assert set(to_columns(ALL_SET)) == set(OPTION_COLUMNS)
    assert from_columns(to_columns(ALL_SET)) == ALL_SET
    assert from_columns(to_columns(RunOptions())) == RunOptions()
    assert from_columns({}) == RunOptions()  # a row without the columns reads as the defaults


def test_an_empty_context_is_stored_as_no_value():
    options = RunOptions(request_context={}, model_settings={}, client_context=[])
    assert to_columns(options) == to_columns(RunOptions())
    values = option_columns(options)
    assert all(isinstance(values[name], Null) for name in ("request_context", "model_settings", "client_context"))
    assert all(isinstance(option_columns(RunOptions())[name], Null) for name in ("draft_spec", "client_tools"))


def test_a_child_gets_exactly_the_inherited_options():
    child = ALL_SET.for_child()
    for f in dataclasses.fields(RunOptions):
        default = RunOptions()
        expected = getattr(ALL_SET, f.name) if f.name in inherited_fields(RunOptions) else getattr(default, f.name)
        assert getattr(child, f.name) == expected, f.name


def test_the_inherit_flag_is_what_for_child_reads():
    """The mechanism, on a class with both kinds of field (every real option is `inherit=False` today)."""

    @dataclasses.dataclass(frozen=True, kw_only=True)
    class Sample:
        kept: str | None = option(inherit=True)
        dropped: str | None = option(inherit=False)
        kept_flag: bool = option(inherit=True, default=False)

    from eap_schemas.run_options import for_child

    assert inherited_fields(Sample) == ("kept", "kept_flag")
    assert for_child(Sample(kept="a", dropped="b", kept_flag=True)) == Sample(kept="a", kept_flag=True)
