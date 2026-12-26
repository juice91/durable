"""Secret names and references, shared by the API, the worker and Studio-facing validation.

An agent never sees a secret value, only a reference `secret:<name>`; the worker resolves the
reference right before the value is used. No I/O here.

`substitute_refs` is the one walker over a value that may hold references: every collector and every
resolver is built on it. A reference is a whole string; where a position allows it (`embedded`), it may
also sit inside a longer string (`Bearer secret:<name>`)."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import StringConstraints

SECRET_NAME_PATTERN = r"^[a-z][a-z0-9_.-]{0,63}$"
SECRET_REF_PREFIX = "secret:"
SECRET_VALUE_MAX_CHARS = 8192
# A tag is a plain word (`prod`) or `key:value` (`env:prod`): metadata a person writes, never part of the value.
SECRET_TAG_PATTERN = r"^[a-z0-9][a-z0-9_.-]*(:[a-z0-9][a-z0-9_.-]*)?$"
SECRET_TAG_MAX_CHARS = 64
MAX_SECRET_TAGS = 16
MAX_AGENT_SECRETS = 32  # AgentSpec.secrets (as MAX_AGENT_TOOLS)

_NAME = re.compile(SECRET_NAME_PATTERN)
_TAG = re.compile(SECRET_TAG_PATTERN)
# A reference inside a longer string: not preceded by a name character, the name greedy.
EMBEDDED_REF = re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(SECRET_REF_PREFIX) + "(" + SECRET_NAME_PATTERN[1:-1] + ")")

# (name, path) -> the text that replaces the reference, or None to leave it as written.
Replace = Callable[[str, "tuple[Any, ...]"], "str | None"]

# `Annotated` validator for a secret name in a pydantic model.
SecretName = Annotated[str, StringConstraints(pattern=SECRET_NAME_PATTERN)]


def is_secret_name(value: object) -> bool:
    # `$` also matches before a trailing newline, so use fullmatch.
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def is_secret_tag(value: object) -> bool:
    return isinstance(value, str) and len(value) <= SECRET_TAG_MAX_CHARS and _TAG.fullmatch(value) is not None


def normalize_secret_tags(value: object) -> list[str]:
    """The tags of a secret, sorted and each once. ValueError names the position of a bad entry and never its text
    (a value pasted into a tags field by mistake must not come back in an error)."""
    if not isinstance(value, (list, tuple)):
        raise ValueError("tags must be a list")
    for position, tag in enumerate(value, start=1):
        if not is_secret_tag(tag):
            raise ValueError(
                f"tag {position} must be a word or key:value of lowercase letters, digits, '_', '.' or '-', "
                f"at most {SECRET_TAG_MAX_CHARS} characters"
            )
    found = sorted(set(value))
    if len(found) > MAX_SECRET_TAGS:
        raise ValueError(f"a secret takes at most {MAX_SECRET_TAGS} tags")
    return found


def is_secret_ref(value: object) -> str | None:
    """The name when `value` is exactly `secret:<valid name>`, else None."""
    if not isinstance(value, str) or not value.startswith(SECRET_REF_PREFIX):
        return None
    name = value[len(SECRET_REF_PREFIX):]
    return name if is_secret_name(name) else None


def substitute_refs(value: Any, replace: Replace, *, embedded: bool = False, path: tuple[Any, ...] = ()) -> Any:
    """`value` (nested dicts, lists and tuples; keys are never read) with each reference given to
    `replace(name, path)`, `path` being the keys and indexes that lead to the string."""
    if isinstance(value, str):
        if embedded:

            def one(match: re.Match[str]) -> str:
                found = replace(match.group(1), path)
                return match.group(0) if found is None else found

            return EMBEDDED_REF.sub(one, value)
        name = is_secret_ref(value)
        found = None if name is None else replace(name, path)
        return value if found is None else found
    if isinstance(value, Mapping):
        return {k: substitute_refs(v, replace, embedded=embedded, path=(*path, k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        items = [substitute_refs(v, replace, embedded=embedded, path=(*path, i)) for i, v in enumerate(value)]
        return items if isinstance(value, list) else tuple(items)
    return value


def secret_names(value: Any, *, embedded: bool = False) -> list[str]:
    """The secret names `value` refers to (sorted, each once)."""
    found: set[str] = set()

    def collect(name: str, _path: tuple[Any, ...]) -> None:
        found.add(name)

    substitute_refs(value, collect, embedded=embedded)
    return sorted(found)


@dataclass(frozen=True)
class SecretArguments:
    """Where a tool's arguments may refer to secrets (part of a tool's declaration).

    `only`: the argument names whose references are resolved (None: every argument; (): none).
    `embedded`: the arguments in which a reference may sit inside a longer string.
    `without_approval`: the arguments in which a reference a model chose needs no person's approval."""

    only: tuple[str, ...] | None = None
    embedded: tuple[str, ...] = ()
    without_approval: tuple[str, ...] = ()

    def accepts(self, argument: str) -> bool:
        return self.only is None or argument in self.only

    def substitute(self, args: Mapping[str, Any], replace: Replace) -> dict[str, Any]:
        """`args` with each reference in a position that resolves given to `replace`; `path` starts with the
        argument name."""
        return {
            key: substitute_refs(value, replace, embedded=key in self.embedded, path=(key,))
            if self.accepts(key) else value
            for key, value in args.items()
        }

    def names(self, args: Any, *, skip: tuple[str, ...] = ()) -> list[str]:
        """The secret names a call's arguments refer to, in the positions that resolve (sorted, each once)."""
        if not isinstance(args, Mapping):
            return []
        found: set[str] = set()

        def collect(name: str, _path: tuple[Any, ...]) -> None:
            found.add(name)

        self.substitute({k: v for k, v in args.items() if k not in skip}, collect)
        return sorted(found)

    def names_needing_approval(self, args: Any) -> list[str]:
        return self.names(args, skip=self.without_approval)


__all__ = [
    "EMBEDDED_REF",
    "Replace",
    "SecretArguments",
    "secret_names",
    "substitute_refs",
    "SECRET_NAME_PATTERN",
    "SECRET_REF_PREFIX",
    "SECRET_VALUE_MAX_CHARS",
    "SecretName",
    "is_secret_name",
    "is_secret_ref",
    "MAX_SECRET_TAGS",
    "MAX_AGENT_SECRETS",
    "SECRET_TAG_MAX_CHARS",
    "SECRET_TAG_PATTERN",
    "is_secret_tag",
    "normalize_secret_tags",
]
