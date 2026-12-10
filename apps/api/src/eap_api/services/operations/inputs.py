"""What an approver types or picks on an operation card, while it travels (design: "Studio operations as cards", 4.6).

A value is a credential, a name or a file id. It is sent once, in the body of the REST approve request, is wrapped in
`InputValues` at once and handed to the one `execute` that needs it. It is never stored: not in an event, a proposal, an
audit row or a log, and no refusal or failure message may repeat it (`scrub`). `InputValues` helps by being hard to leak:
its `repr` names the fields only, and it cannot be pickled or copied into a queue or a cache.

No I/O, no web framework.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any

from eap_schemas.operations import INPUT_NAME_PATTERN, MAX_INPUT_FIELDS, MAX_INPUT_VALUE_CHARS

from eap_api.text_checks import unstorable_reason

SCRUBBED = "[input]"
MIN_SCRUBBED_CHARS = 4  # a shorter value would mask ordinary words in a message

_NAME = re.compile(INPUT_NAME_PATTERN)


def check_inputs(raw: Any) -> dict[str, str]:
    """`raw` as a mapping of field names to values, or a ValueError that says what is wrong with its shape and never
    repeats a name or a value (the message may reach an answer or a log)."""
    if not isinstance(raw, Mapping):
        raise ValueError("inputs must be an object that maps input field names to text")
    if len(raw) > MAX_INPUT_FIELDS:
        raise ValueError(f"inputs may name at most {MAX_INPUT_FIELDS} fields")
    checked: dict[str, str] = {}
    for name, value in raw.items():
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError("an input field name is not valid")
        if not isinstance(value, str) or not 1 <= len(value) <= MAX_INPUT_VALUE_CHARS:
            raise ValueError(f"an input value must be text of 1 to {MAX_INPUT_VALUE_CHARS} characters")
        if unstorable_reason(value) is not None:
            raise ValueError("an input value holds a character that cannot be stored")
        checked[name] = value
    return checked


class InputValues(Mapping[str, str]):
    """The values an approver supplied, by field name. Read-only; never shown by `repr`; cannot be pickled or copied."""

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, str] | None = None) -> None:
        self._values: dict[str, str] = dict(values or {})

    @classmethod
    def from_body(cls, raw: Any) -> InputValues:
        return cls(check_inputs(raw))

    def __getitem__(self, name: str) -> str:
        return self._values[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"InputValues({', '.join(sorted(self._values))})"

    __str__ = __repr__

    def __reduce__(self) -> Any:
        raise TypeError("input values are never copied or pickled")

    def __reduce_ex__(self, protocol: int) -> Any:
        raise TypeError("input values are never copied or pickled")

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._values))

    def scrub(self, text: str) -> str:
        """`text` with every value of four characters or more replaced by `[input]`: a service may echo what it was
        given, and that must not reach a stored message or an answer."""
        for value in sorted(self._values.values(), key=len, reverse=True):
            if len(value) >= MIN_SCRUBBED_CHARS:
                text = text.replace(value, SCRUBBED)
        return text


NO_INPUTS = InputValues()

__all__ = ["InputValues", "NO_INPUTS", "SCRUBBED", "check_inputs"]
