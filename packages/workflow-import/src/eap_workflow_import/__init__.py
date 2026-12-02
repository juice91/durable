"""Converts an n8n or Dify workflow file into Architect-format drafts and a report.

Pure: bytes and an allowlist in, an `ImportBundle` out. Nothing is written, fetched or logged, and a file that cannot be
converted raises `ImportRejected` with a code, never with the file's text.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

from eap_schemas.architect import Allowlist
from eap_workflow_import.build import Context, bundle, findings
from eap_workflow_import.dify import convert_dify
from eap_workflow_import.errors import ERROR_CODES, ImportRejected
from eap_workflow_import.findings import DetectedEmail, DetectedSecret, Findings
from eap_workflow_import.model import (
    BoundSecret,
    ConversionReport,
    EmailInput,
    ImportBundle,
    ImportSource,
    ImportWarning,
    OpenItem,
    RequiredConnection,
    RequiredSecret,
    SourceFormat,
    StepSource,
)
from eap_workflow_import.n8n import convert_n8n
from eap_workflow_import.parse import MAX_BYTES, load_document

_VERSION = re.compile(r"^[0-9A-Za-z.\-]{1,20}$")


def _format_of(document: Any) -> SourceFormat:
    if isinstance(document, dict):
        if isinstance(document.get("nodes"), list) and isinstance(document.get("connections"), dict):
            return "n8n"
        if "nodes" in document and "connections" in document:
            raise ImportRejected("not_a_workflow")
        if isinstance(document.get("app"), dict):
            if isinstance(document.get("workflow"), dict):
                return "dify"
            raise ImportRejected("not_a_workflow")  # a chat or completion app: no graph to convert
    raise ImportRejected("unknown_format")


def detect_format(content: bytes) -> SourceFormat:
    return _format_of(load_document(content))


def _file_name(name: str | None, context: Context) -> str:
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    return context.clean.literal(base, 120).strip() or "workflow"


def convert(content: bytes, *, allowlist: Allowlist, format: str | None = None,
            file_name: str | None = None) -> ImportBundle:
    """The drafts and the report of one file, the same for the same bytes, name and allowlist."""
    return convert_with_findings(content, allowlist=allowlist, format=format, file_name=file_name)[0]


def convert_with_findings(
    content: bytes, *, allowlist: Allowlist, format: str | None = None, file_name: str | None = None,
    secret_names: Mapping[str, str] | None = None, email_defaults: Iterable[str] = (),
) -> tuple[ImportBundle, Findings]:
    """`convert`, plus what a person confirms about the file: its literal secrets (with their values) and addresses.
    `secret_names` maps a detected secret's key to the name the draft refers to it by; `email_defaults` names the
    detected addresses that become their input's default. Neither changes the keys."""
    document = load_document(content)
    try:
        found = _format_of(document)
        if format is not None and format != found:
            raise ImportRejected("not_a_workflow")
        version = document.get("version") if found == "dify" else None
        version = str(version) if isinstance(version, (str, int, float)) else None
        source = ImportSource(
            format=found, sha256=hashlib.sha256(content).hexdigest(), file_name="workflow",
            format_version=version if version and _VERSION.fullmatch(version) else None,
        )
        context = Context(source, allowlist, secret_names, email_defaults)
        context.source = source.model_copy(update={"file_name": _file_name(file_name, context)})
        converter = convert_n8n if found == "n8n" else convert_dify
        made = bundle(context, converter(context, document))
        return made, findings(context, made)
    except ImportRejected:
        raise
    except Exception:  # an unforeseen shape: only the code leaves, the cause would quote the file
        raise ImportRejected("conversion_failed") from None


__all__ = [
    "ERROR_CODES",
    "MAX_BYTES",
    "BoundSecret",
    "ConversionReport",
    "DetectedEmail",
    "DetectedSecret",
    "EmailInput",
    "Findings",
    "ImportBundle",
    "ImportRejected",
    "ImportSource",
    "ImportWarning",
    "OpenItem",
    "RequiredConnection",
    "RequiredSecret",
    "SourceFormat",
    "StepSource",
    "convert",
    "convert_with_findings",
    "detect_format",
]
