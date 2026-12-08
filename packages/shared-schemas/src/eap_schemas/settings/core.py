"""A setting, and the one parser with its one failure rule.

Unset or blank means the declared default. Any other value must satisfy the declared type and bounds, else
`SettingError`, which names the variable and the rule and never repeats the value (it may be a secret, or a secret put in
the wrong variable). Surrounding whitespace is not part of a value."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

KINDS = ("str", "int", "float", "bool", "choice")
TIERS = ("deploy", "tuning", "dev")
# Who reads a setting. `api` and `worker` check theirs at startup; the others are listed for the documentation.
PROCESSES = ("api", "worker", "migrate", "cli", "studio", "compose")

TRUE_WORDS = ("1", "true", "yes", "on")
FALSE_WORDS = ("0", "false", "no", "off")

# ASCII digits only: int() and float() would also take "+5", "1_000" and non-ASCII digits.
_INT = re.compile(r"-?[0-9]+")
_FLOAT = re.compile(r"-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")

Value = str | int | float | bool | None


class SettingError(ValueError):
    """One variable holds a value that breaks its rule."""

    def __init__(self, name: str, rule: str) -> None:
        super().__init__(name, rule)
        self.name = name
        self.rule = rule

    def __str__(self) -> str:
        return f"{self.name} must be {self.rule}"


class SettingsError(ValueError):
    """Every invalid setting of a process, found at startup."""

    def __init__(self, errors: Sequence[SettingError]) -> None:
        super().__init__(tuple(errors))
        self.errors = tuple(errors)

    def __str__(self) -> str:
        return "; ".join(str(error) for error in self.errors)


@dataclass(frozen=True)
class Setting:
    """One environment variable, declared once (eap_schemas.settings.catalog)."""

    name: str
    kind: str  # one of KINDS; `str` has no rule here (a reader with a richer rule checks it itself)
    default: Value  # None: no value; `default_note` says what that means
    processes: tuple[str, ...]
    tier: str  # deploy: an operator must or may set it; tuning: an internal knob; dev: development and tests only
    section: str  # the heading it is documented under
    description: str  # one line of Markdown; links are relative to docs/
    secret: bool = False
    minimum: float | None = None  # inclusive
    maximum: float | None = None  # inclusive
    above: float | None = None  # exclusive lower bound
    choices: tuple[str, ...] = ()
    words: tuple[str, ...] = ()  # words accepted in place of a number (`off`, `keep`)
    members: tuple[str, ...] = ()  # `str` only: a space-separated list whose every word is one of these
    default_note: str | None = None


def _listed(items: Sequence[str]) -> str:
    quoted = [f"'{item}'" for item in items]
    return quoted[0] if len(quoted) == 1 else f"{', '.join(quoted[:-1])} or {quoted[-1]}"


def rule(setting: Setting) -> str:
    """The rule a value must satisfy, as it completes "<NAME> must be ..."."""
    if setting.kind == "bool":
        return "one of 1/0, true/false, yes/no or on/off"
    if setting.kind == "choice":
        return f"one of {_listed(setting.choices)}"
    if setting.kind == "str":
        if setting.members:
            return f"a space-separated list of {_listed(setting.members)}"
        return "a string"
    noun = "a whole number" if setting.kind == "int" else "a number"
    low, high = setting.minimum, setting.maximum
    if setting.above is not None:
        text = f"{noun} greater than {setting.above:g}"
    elif low is not None and high is not None:
        text = f"{noun} from {_bound(low)} to {_bound(high)}"
    elif low is not None:
        text = f"{noun}, {_bound(low)} or more"
    else:
        text = noun
    return f"{text}, or {_listed(setting.words)}" if setting.words else text


def _bound(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def parse(setting: Setting, raw: str | None) -> Value:
    """The value of `raw` under the setting's rule; the default for None or blank."""
    text = (raw or "").strip()
    if not text:
        return setting.default
    if setting.kind == "str":
        if setting.members and not (text.split() and set(text.split()) <= set(setting.members)):
            raise SettingError(setting.name, rule(setting))
        return text
    lowered = text.lower()
    if setting.kind == "bool":
        if lowered in TRUE_WORDS or lowered in FALSE_WORDS:
            return lowered in TRUE_WORDS
    elif setting.kind == "choice":
        for choice in setting.choices:
            if choice.lower() == lowered:
                return choice
    else:
        if lowered in setting.words:
            return lowered
        pattern, convert = (_INT, int) if setting.kind == "int" else (_FLOAT, float)
        if pattern.fullmatch(text):
            number = convert(text)
            if _in_bounds(setting, number):
                return number
    raise SettingError(setting.name, rule(setting))


def _in_bounds(setting: Setting, number: float) -> bool:
    return (
        (isinstance(number, int) or math.isfinite(number))
        and (setting.minimum is None or number >= setting.minimum)
        and (setting.maximum is None or number <= setting.maximum)
        and (setting.above is None or number > setting.above)
    )
