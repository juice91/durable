"""Deadlines of workflow waits and of whole runs.

A waiting step (``approval``, ``input``) ends at its ``timeout`` (seconds or ISO 8601, counted from the step's
start), at its ``deadline`` (a timestamp with an offset) or after ``timeout_hours``; a run ends at
``limits.max_run_duration`` after it started. One parser for both sides: publishing validates literals with it and
the worker applies it to the value a ``$ref`` or ``$template`` resolved to. Pure (no clock: the caller passes
``now``)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from eap_schemas.workflow_sleep import MAX_SLEEP_SECONDS, SleepValueError, iso_duration_seconds, parse_sleep_until

__all__ = (
    "MAX_RUN_DURATION_SECONDS",
    "MAX_WAIT_SECONDS",
    "MIN_WAIT_SECONDS",
    "SYSTEM_TIMEOUT_ACTOR",
    "TIMED_WAIT_TYPES",
    "WaitKind",
    "WaitValueError",
    "default_run_allowance",
    "parse_deadline",
    "parse_run_duration",
    "parse_timeout",
    "wait_deadline",
)

MIN_WAIT_SECONDS = 1
MAX_WAIT_SECONDS = 90 * 24 * 3600  # one waiting step: 90 days
MAX_RUN_DURATION_SECONDS = 365 * 24 * 3600  # one run: a year
WaitKind = Literal["timeout", "deadline"]
# Step types that wait for someone and take `timeout_hours` / `timeout` / `deadline`.
TIMED_WAIT_TYPES = ("approval", "input")
# `decided_by` of a decision the platform took because nobody decided in time.
SYSTEM_TIMEOUT_ACTOR = "system:timeout"

_FORM = "a whole number of seconds or an ISO 8601 duration such as P3D, PT90M or P2W (no years or months)"


class WaitValueError(ValueError):
    """A deadline value that cannot be used: ``code`` is ``timeout_invalid`` or ``timeout_too_long``. The message
    never repeats the value (it may come from a step's output)."""

    def __init__(self, code: Literal["timeout_invalid", "timeout_too_long"], message: str) -> None:
        self.code = code
        super().__init__(message)


def _duration(value: Any, field: str, maximum: int, too_long: str) -> int:
    seconds = iso_duration_seconds(value)
    if seconds is None:
        raise WaitValueError("timeout_invalid", f"'{field}' must be {_FORM}")
    if seconds < MIN_WAIT_SECONDS:
        raise WaitValueError("timeout_invalid", f"'{field}' must be at least 1 second")
    if seconds > maximum:
        raise WaitValueError("timeout_too_long", too_long)
    return seconds


def parse_timeout(value: Any, field: str = "timeout") -> int:
    """The seconds of a waiting step's `timeout` (or `remind_before`): 1 second to 90 days."""
    return _duration(value, field, MAX_WAIT_SECONDS, f"'{field}' is at most 90 days")


def parse_run_duration(value: Any) -> int:
    """The seconds of `limits.max_run_duration`: 1 second to 365 days."""
    return _duration(value, "max_run_duration", MAX_RUN_DURATION_SECONDS, "'max_run_duration' is at most 365 days")


def parse_deadline(value: Any) -> datetime:
    """An absolute `deadline`: ISO 8601 with a date, a time and an offset."""
    try:
        return parse_sleep_until(value)
    except SleepValueError:
        raise WaitValueError(
            "timeout_invalid",
            "'deadline' must be an ISO 8601 date and time with an offset, such as 2026-12-01T09:00:00+08:00",
        ) from None


def wait_deadline(kind: WaitKind, value: Any, now: float) -> float:
    """When a wait ends (epoch seconds) for a resolved value, at ``now``. A `deadline` in the past is returned as
    it is (the step times out at once); one more than 90 days ahead is ``timeout_too_long``."""
    if kind == "timeout":
        return now + parse_timeout(value)
    try:
        deadline = parse_deadline(value).timestamp()
    except (OverflowError, OSError):  # a year the platform cannot convert
        raise WaitValueError("timeout_invalid", "'deadline' is out of range") from None
    if deadline - now > MAX_WAIT_SECONDS:
        raise WaitValueError("timeout_too_long", "'deadline' is at most 90 days ahead")
    return deadline


def _step_allowance(step: dict[str, Any], hour_seconds: float) -> float:
    kind = step.get("type")
    if kind == "sleep":
        return MAX_SLEEP_SECONDS
    # A `workflow` step waits only as long as its own deadline when it sets one (its child's waits are counted
    # apart, by the worker, from the child's spec).
    if kind == "workflow" and step.get("timeout") is None and step.get("deadline") is None:
        return 0
    if kind not in (*TIMED_WAIT_TYPES, "workflow"):
        return 0
    hours = step.get("timeout_hours")
    if isinstance(hours, (int, float)):
        return hours * hour_seconds
    seconds = iso_duration_seconds(step.get("timeout"))
    # A `deadline`, or a timeout read from the run's data: only its maximum is known at the start.
    return MAX_WAIT_SECONDS if seconds is None else min(seconds, MAX_WAIT_SECONDS)


def default_run_allowance(spec: Any, hour_seconds: float) -> float:
    """What a run of a stored spec (JSON) WITHOUT ``limits.max_run_duration`` may live beyond the platform's default:
    the longest single wait the spec can make, at any depth, counted once (a sleep counts 30 days, an approval or
    input step its own timeout, 90 days when that is only known at run time). Never the sum of the waits."""
    steps = spec.get("steps") if isinstance(spec, dict) else None
    best: float = 0
    for step in steps or ():
        if isinstance(step, dict):
            best = max(best, _step_allowance(step, hour_seconds), default_run_allowance(step.get("body"), hour_seconds))
    return best
