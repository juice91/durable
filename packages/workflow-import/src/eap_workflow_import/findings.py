"""What a person confirms before an import: the literal secrets of the file and its e-mail addresses.

A literal secret becomes a `secret:` reference in the draft; its value is only here, in `Findings`, which is never
serialised with a bundle. An address becomes a workflow input: while a node is translated it is a marker no file can
write (it holds the file's own hash), and the laid-out steps then read the input in its place."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field as dataclass_field
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from eap_schemas.secrets import SECRET_VALUE_MAX_CHARS
from eap_workflow_import.clean import EMAIL, SECRET_PATTERN, SECRET_REFERENCE, Cleaner, sensitive_name

MAX_EMAILS = 100
_MAX_SCANNED = 16_000  # characters of one string that are searched for addresses
_URL_USERINFO = re.compile(r"://[^/\s?#:@]*(?::[^/\s?#@]*)?@")
# Parameter names that say nothing about what an address is for: the name above them does.
_PLAIN_FIELDS = frozenset({
    "value", "values", "parameter", "parameters", "data", "body", "json", "assignments", "options", "rules",
    "conditions",
})
# The keys of a step whose strings are values a run resolves.
_VALUE_KEYS = frozenset({"params", "input", "cases", "items", "state", "until", "while", "carry"})


@dataclass(frozen=True)
class DetectedSecret:
    key: str  # the placeholder reference of this place, e.g. "secret:import-ab12cd34-1"
    node: str
    field: str
    hint: str
    suggested_name: str
    used_by: tuple[str, ...]
    value: str = dataclass_field(default="", repr=False)


@dataclass(frozen=True)
class DetectedEmail:
    key: str
    input: str
    workflow: int  # the index of the workflow in the bundle
    node: str
    field: str
    address: str = dataclass_field(default="", repr=False)


@dataclass(frozen=True)
class Findings:
    secrets: tuple[DetectedSecret, ...] = ()
    emails: tuple[DetectedEmail, ...] = ()
    # Step id -> the cleaned parameters of an open item's source node (eap_workflow_import.parameters).
    open_parameters: dict[str, Any] = dataclass_field(default_factory=dict, repr=False)


def slug(text: str, fallback: str) -> str:
    """`text` as a lower-case name that starts with a letter."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    found = re.sub(r"[^a-z0-9]+", "_", spaced.lower()).strip("_")[:60].rstrip("_")
    return found if found[:1].isalpha() else fallback


def numbered(name: str, taken: Iterable[str]) -> str:
    taken, found, number = set(taken), name, 1
    while found in taken:
        number += 1
        found = f"{name[:60]}_{number}"
    return found


def label(text: Any) -> str:
    """A node's name as the person is shown it: cleaned like any other prose, without adding to the report."""
    return Cleaner(lambda _code: None).text(text, 80)


def storable(value: Any) -> bool:
    """Whether `value` can be stored as a secret: a literal of the file, not a name of a stored one."""
    return (isinstance(value, str) and 0 < len(value) <= SECRET_VALUE_MAX_CHARS and "\x00" not in value
            and not SECRET_REFERENCE.search(value) and _encodable(value))


def _encodable(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def name_secrets(found: list[tuple[str, str, str, str, str, str]]) -> tuple[DetectedSecret, ...]:
    """`(key, value, node, field, hint, step id)` rows as detected secrets with suggested names: one name per value,
    and no name or node label that holds a value."""
    values = {slug(row[1], "") for row in found}
    values = {v for v in values if len(v) >= 6}

    def holds_a_value(text: str) -> bool:
        flat = slug(text, "")
        return any(v in flat or (len(flat) >= 6 and flat in v) for v in values)

    names: dict[str, str] = {}
    out = []
    for key, value, node, where, hint, step_id in found:
        shown = "[node]" if holds_a_value(node) else node
        if value not in names:
            wanted = slug(f"{'' if shown == '[node]' else shown} {where.split(' ', 1)[-1]}", "import_secret")
            if holds_a_value(wanted):
                wanted = "import_secret"
            names[value] = numbered(wanted, names.values())
        out.append(DetectedSecret(key, shown, where, hint, names[value], (step_id,), value))
    return tuple(out)


@dataclass
class Address:
    number: int
    address: str
    field: str
    node: str
    node_type: str
    step_id: str | None = None


class Addresses:
    """The addresses of the workflow being translated."""

    def __init__(self, nonce: str) -> None:
        self._marker = re.compile("" + re.escape(nonce) + ":([0-9]+)")
        self._nonce = nonce
        self._found: dict[str, Address] = {}
        self._count = 0
        self.node = self.node_type = ""

    def add(self, address: str, where: str) -> Address | None:
        if (known := self._found.get(address)) is None:
            if self._count >= MAX_EMAILS:
                return None
            self._count += 1
            shown = "email" if EMAIL.search(where) or SECRET_PATTERN.search(where) else label(where)
            known = self._found[address] = Address(self._count, address, shown, self.node, self.node_type)
        return known

    def marker(self, address: str) -> str | None:
        found = self.add(address, "email")
        return None if found is None else f"{self._nonce}:{found.number}"

    def count(self) -> int:
        return self._count

    def since(self, count: int) -> list[Address]:
        return [a for a in self._found.values() if a.number > count]

    def partial(self, value: Any) -> bool:
        """Whether `value` is text around an address: a condition cannot compare with that."""
        return isinstance(value, str) and bool(self._marker.search(value)) and not self._marker.fullmatch(value)

    def scan(self, value: Any, where: str = "email", depth: int = 0) -> None:
        """Note every address in a node's parameters under the name of the field that holds it. Credential fields and
        keys are never read as addresses."""
        if depth > 24 or sensitive_name(where):
            return
        if isinstance(value, dict):
            name = value.get("name", value.get("key"))
            for key, item in list(value.items())[:200]:
                if key in ("name", "key") and "value" in value:
                    continue
                inner = str(key)
                if key == "value" and isinstance(name, str) and name:
                    inner = name
                elif inner in _PLAIN_FIELDS and where != "email":
                    inner = where
                self.scan(item, inner, depth + 1)
        elif isinstance(value, list):
            for item in value[:200]:
                self.scan(item, where, depth + 1)
        elif isinstance(value, str):
            self._scan_text(value[:_MAX_SCANNED], where, depth)

    def _scan_text(self, text: str, where: str, depth: int) -> None:
        if SECRET_PATTERN.search(text):
            return
        stripped = text.lstrip("=").strip()
        if stripped[:1] in ("{", "["):
            try:
                self.scan(json.loads(stripped), where, depth + 1)
                return
            except (ValueError, RecursionError):
                pass
        if where in ("headers", "params"):  # Dify writes one `name:value` per line
            for line in text.splitlines()[:50]:
                name, colon, rest = line.partition(":")
                if colon and name.strip():
                    self.scan(rest.strip(), name.strip(), depth + 1)
            return
        text = _URL_USERINFO.sub("://", text)
        if text.startswith(("http://", "https://")) and "?" in text:
            try:
                parts = urlsplit(text)
                for name, item in parse_qsl(parts.query)[:100]:
                    self.scan(item, name, depth + 1)
                text = parts.path
            except ValueError:
                pass
        for match in EMAIL.finditer(unquote(text) if "%40" in text else text):
            self.add(match.group(0), where)

    # ------------------------------------------------------------------ one workflow
    def apply(self, steps: list[dict[str, Any]], taken: Iterable[str]) -> tuple[
            list[dict[str, Any]], list[tuple[str, Address]], set[str]]:
        """The laid-out steps with each marker replaced by its input: `(steps, [(input name, address)], the inputs a
        step reads)`. Starts the next workflow."""
        named: list[tuple[str, Address]] = []
        names: dict[int, str] = {}
        used = list(taken)
        for found in self._found.values():
            name = numbered(slug(found.field, "email"), used)
            used.append(name)
            names[found.number] = name
            named.append((name, found))
        self._found = {}
        read: set[str] = set()

        def placed(text: str) -> str:
            def one(match: re.Match[str]) -> str:
                name = names.get(int(match.group(1)))
                if name is None:
                    return "[email removed]"
                read.add(name)
                return "{{ input." + name + " }}"
            return self._marker.sub(one, text)

        def plain(text: str) -> str:
            return self._marker.sub("[email removed]", text)

        def value(item: Any, template: bool = False) -> Any:
            if isinstance(item, str):
                if not self._marker.search(item):
                    return item
                if template:
                    return placed(item)
                whole = self._marker.fullmatch(item)
                if whole and (name := names.get(int(whole.group(1)))) is not None:
                    read.add(name)
                    return {"$ref": f"input.{name}"}
                return {"$template": placed(item)}
            if isinstance(item, dict):
                return {k: value(v, template or k == "$template") for k, v in item.items()}
            if isinstance(item, list):
                return [value(v, template) for v in item]
            return item

        def other(item: Any) -> Any:
            if isinstance(item, str):
                return plain(item)
            if isinstance(item, dict):
                return {k: other(v) for k, v in item.items()}
            if isinstance(item, list):
                return [other(v) for v in item]
            return item

        def step(item: dict[str, Any]) -> dict[str, Any]:
            out = {}
            for key, entry in item.items():
                if key == "body" and isinstance(entry, dict) and "steps" in entry:
                    out[key] = {**entry, "steps": [step(s) for s in entry["steps"]]}
                else:
                    out[key] = value(entry) if key in _VALUE_KEYS else other(entry)
            return out

        return [step(s) for s in steps], named, read
