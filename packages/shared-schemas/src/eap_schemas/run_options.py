"""The per-run options of a run, defined once.

A run row carries, besides its identity and bookkeeping, a few options the caller or the platform chose for that run
(its request context, the model it runs on, the settings it overrides, the draft it snapshots, ...). `RunOptions` is the
one object that holds them: every place that creates a run row takes one (`eap_run_store`), and every field says whether
a child run (an agent step's run, a tool-called child, an eval case's run) inherits it. Adding an option is one field here,
one nullable `runs` column (an expand-only migration) and its use; no creator grows a keyword.

The column mapping (`to_columns`, `from_columns`) is storage and lives in `eap_run_store.run_options`. This module depends
on nothing.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any, TypeVar

INHERIT = "inherit"  # the `dataclasses.field` metadata key

_T = TypeVar("_T")


def option(*, inherit: bool, default: Any = None, default_factory: Any = dataclasses.MISSING) -> Any:
    """A `RunOptions` field. `inherit`: whether a child run keeps the parent's value (else the child gets the default)."""
    metadata = {INHERIT: inherit}
    if default_factory is not dataclasses.MISSING:
        return field(default_factory=default_factory, metadata=metadata)
    return field(default=default, metadata=metadata)


def inherited_fields(cls: type) -> tuple[str, ...]:
    """The names of the dataclass `cls`'s fields declared `inherit=True`."""
    return tuple(f.name for f in dataclasses.fields(cls) if f.metadata[INHERIT])


def for_child(options: _T) -> _T:
    """`options` with every field not declared `inherit=True` reset to its default."""
    cls = type(options)
    keep = set(inherited_fields(cls))
    return cls(**{name: getattr(options, name) for name in keep})


@dataclass(frozen=True, kw_only=True)
class RunOptions:
    """One field per option column of `runs`; the defaults are what a run created without options has.

    `inherit` says what a child run gets: True keeps the parent's value, False resets it to the default. Every field is
    False today: no site that creates a child run copies an option from its parent (an eval case's run gets its target
    snapshot from the eval run's own step arguments, not by inheriting). A new option decides here, once, instead of at
    each creation site."""

    # The validated request context (declared fields only); None or empty is stored as NULL. A child never gets its
    # parent's: a workflow's agent step runs with the context its own input declares (none).
    request_context: dict[str, Any] | None = option(inherit=False)
    # An AG-UI turn's free-form client context ([{description, value}]); a turn only.
    client_context: list[dict[str, str]] | None = option(inherit=False)
    # The model settings overrides the caller set (only the fields it set); None or empty is stored as NULL.
    model_settings: dict[str, Any] | None = option(inherit=False)
    # The agent draft snapshot of a draft test run (agent_version NULL). Never inherited: a child runs a published
    # version, and ck_runs_kind_target allows exactly one of agent_version and draft_spec.
    draft_spec: dict[str, Any] | None = option(inherit=False)
    # The effective model `provider:name`, and whether it differs from the version's at the caller's request.
    model_id: str | None = option(inherit=False)
    model_overridden: bool = option(inherit=False, default=False)
    # An AG-UI turn's client tool declarations and its results for the previous turn's pending calls; a turn only.
    client_tools: list[dict[str, Any]] | None = option(inherit=False)
    client_tool_results: list[dict[str, Any]] | None = option(inherit=False)
    # A workflow run that pauses after each top-level step; a child workflow does not.
    pause_after_each_step: bool = option(inherit=False, default=False)

    def for_child(self) -> RunOptions:
        """The options of a child run of this run: the fields declared `inherit=True`, the others at their defaults."""
        return for_child(self)
