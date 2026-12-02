"""Parsing is hostile-input parsing: bounded in size, depth and count before anything is built, YAML with the safe
loader and no aliases, no tag that constructs an object, no remote reference."""

from __future__ import annotations

import json
from typing import Any

import yaml

from eap_workflow_import.errors import ImportRejected

MAX_BYTES = 2 * 1024 * 1024
MAX_DEPTH = 64
MAX_NODES = 500  # source workflow nodes
MAX_ITEMS = 200_000  # parsed values of any kind
MAX_LINKS = 2000  # connections between nodes: the layout compares paths with each other


def _check_json_depth(text: str) -> None:
    """Bracket depth outside strings, counted without recursion, before json builds anything."""
    depth = 0
    quoted = escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                raise ImportRejected("too_deep")
        elif char in "]}":
            depth -= 1


def _reject_constant(_value: str) -> Any:
    raise ImportRejected("parse_failed")


def _load_yaml(text: str) -> Any:
    depth = seen = 0
    # The event stream is produced without recursion and without building values: bound it first.
    for event in yaml.parse(text, Loader=yaml.SafeLoader):
        seen += 1
        if seen > MAX_ITEMS:
            raise ImportRejected("too_many_nodes")
        if isinstance(event, yaml.AliasEvent):
            raise ImportRejected("aliases_refused")
        if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
            depth += 1
            if depth > MAX_DEPTH:
                raise ImportRejected("too_deep")
        elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
            depth -= 1
    return yaml.load(text, Loader=yaml.SafeLoader)  # noqa: S506 - the safe loader


def load_document(content: bytes) -> Any:
    """The file as plain JSON-like values, or ImportRejected."""
    if len(content) > MAX_BYTES:
        raise ImportRejected("too_large")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportRejected("not_utf8") from None
    try:
        if text.lstrip()[:1] in ("{", "["):
            _check_json_depth(text)
            return json.loads(text, parse_constant=_reject_constant)
        if (document := _load_yaml(text)) is None:
            raise ImportRejected("parse_failed")
        return document
    except ImportRejected:
        raise
    except Exception:  # a parser's message quotes the file; only the code leaves
        raise ImportRejected("parse_failed") from None
