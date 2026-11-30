"""The values of a workflow's `sleep` step: a `duration` or an `until` timestamp.

One parser for both sides: publishing validates a literal with it, and the worker applies it to the
value a ``$ref`` or ``$template`` resolved to. Pure (no clock: the caller passes ``now``)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

__all__ = (
    "MAX_SLEEP_SECONDS",
    "MIN_SLEEP_SECONDS",
    "SleepKind",
    "SleepValueError",
    "iso_duration_seconds",
    "parse_sleep_duration",
    "parse_sleep_until",
    "sleep_wake_at",
)

MIN_SLEEP_SECONDS = 1
MAX_SLEEP_SECONDS = 30 * 24 * 3600  # 30 days
SleepKind = Literal["duration", "until"]

_RANGE = "a sleep lasts between 1 second and 30 days"
# Weeks, or days and a time part. No years or months (their length is not fixed) and whole numbers only.
_DURATION = re.compile(
    r"P(?:(?P<weeks>\d{1,9})W|(?:(?P<days>\d{1,9})D)?(?:T(?:(?P<hours>\d{1,9})H)?(?:(?P<minutes>\d{1,9})M)?"
    r"(?:(?P<seconds>\d{1,9})S)?)?)"
)
_UNIT_SECONDS = {"weeks": 604800, "days": 86400, "hours": 3600, "minutes": 60, "seconds": 1}


class SleepValueError(ValueError):
    """A `duration` or `until` that cannot be slept: ``code`` is ``sleep_invalid`` or ``sleep_too_long``.
    The message never repeats the value (it may come from a step's output)."""

    def __init__(self, code: Literal["sleep_invalid", "sleep_too_long"], message: str) -> None:
        self.code = code
        super().__init__(message)


def _bad_duration() -> SleepValueError:
    return SleepValueError(
        "sleep_invalid",
        "'duration' must be a whole number of seconds or an ISO 8601 duration such as P3D, PT90M or P1DT12H "
        "(hours, minutes and seconds follow a T; years and months are not accepted)",
    )


def iso_duration_seconds(value: Any) -> int | None:
    """The seconds of an integer number of seconds or an ISO 8601 duration string (no years or months, whole
    numbers only), unbounded; None when `value` is neither."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return None
    match = _DURATION.fullmatch(value)
    parts = {k: v for k, v in match.groupdict().items() if v is not None} if match else {}
    if not parts or value.endswith("T"):
        return None
    return sum(int(number) * _UNIT_SECONDS[unit] for unit, number in parts.items())


def parse_sleep_duration(value: Any) -> int:
    """The seconds of a `duration`: an integer number of seconds or an ISO 8601 duration string."""
    seconds = iso_duration_seconds(value)
    if seconds is None:
        raise _bad_duration()
    if seconds < MIN_SLEEP_SECONDS:
        raise SleepValueError("sleep_invalid", _RANGE)
    if seconds > MAX_SLEEP_SECONDS:
        raise SleepValueError("sleep_too_long", _RANGE)
    return seconds


def parse_sleep_until(value: Any) -> datetime:
    """An `until` timestamp: ISO 8601 with a date, a time and an offset (``Z`` or ``+08:00``)."""
    problem = SleepValueError(
        "sleep_invalid",
        "'until' must be an ISO 8601 date and time with an offset, such as 2026-12-01T09:00:00+08:00",
    )
    if not isinstance(value, str) or "T" not in value:
        raise problem
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise problem from None
    if parsed.utcoffset() is None:
        raise problem
    return parsed


def sleep_wake_at(kind: SleepKind, value: Any, now: float) -> float:
    """When to wake (epoch seconds) for a resolved value, at ``now``. An `until` in the past is returned as
    it is (the step continues at once); one more than 30 days ahead is ``sleep_too_long``."""
    if kind == "duration":
        return now + parse_sleep_duration(value)
    try:
        wake_at = parse_sleep_until(value).timestamp()
    except (OverflowError, OSError):  # a year the platform cannot convert
        raise SleepValueError("sleep_invalid", "'until' is out of range") from None
    if wake_at - now > MAX_SLEEP_SECONDS:
        raise SleepValueError("sleep_too_long", _RANGE)
    return wake_at
