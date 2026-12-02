"""The converter's output: a value, not a stored model. The report holds codes, ids and node types, no file text and no
values."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from eap_schemas.architect import ArchitectAgentSpec, ArchitectWorkflowSpec, TodoReason

SourceFormat = Literal["n8n", "dify"]
Outcome = Literal["lossless", "needs_setup", "partial", "rejected"]
# Warnings that tell a person something without the draft behaving differently from the file. Every other warning means
# a person must look, so the outcome is at most `partial`.
HARMLESS_WARNINGS = frozenset({"model_replaced", "secret_name_assumed"})


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ImportSource(_Model):
    format: SourceFormat
    format_version: str | None
    sha256: str
    file_name: str


class StepSource(_Model):
    source_node_type: str
    step_id: str | None  # None: the node leaves no step of its own


class OpenItem(_Model):
    code: TodoReason
    step_id: str
    source_node_type: str


class RequiredSecret(_Model):
    reference: str  # "secret:import-<file>-<n>": a name no existing secret has
    used_by: tuple[str, ...]
    hint: str  # the kind of authentication and the host it goes to


class BoundSecret(_Model):
    reference: str  # "secret:<the name a person chose>"
    used_by: tuple[str, ...]


class EmailInput(_Model):
    """A workflow input that stands for an address of the file. The address is not in the report."""

    key: str
    input: str
    workflow: int  # the index of the workflow
    step_id: str | None  # the step of the node that held it
    source_node_type: str
    has_default: bool


class RequiredConnection(_Model):
    kind: Literal["connected_account", "mcp_server", "knowledge_base"]
    service: str
    used_by: tuple[str, ...]


class ImportWarning(_Model):
    code: str
    step_id: str | None = None
    source_node_type: str | None = None
    detail: str | None = None  # an identifier or a number, never text of the file


class ConversionReport(_Model):
    outcome: Outcome
    steps: tuple[StepSource, ...]
    open_items: tuple[OpenItem, ...]
    required_secrets: tuple[RequiredSecret, ...]
    required_connections: tuple[RequiredConnection, ...]
    warnings: tuple[ImportWarning, ...]
    review: tuple[str, ...]  # the agents whose instructions came from the file
    bound_secrets: tuple[BoundSecret, ...] = ()
    email_inputs: tuple[EmailInput, ...] = ()


class ImportBundle(_Model):
    source: ImportSource
    workflows: tuple[ArchitectWorkflowSpec, ...]
    agents: tuple[ArchitectAgentSpec, ...]
    suggested: tuple[str, ...]  # schedules and webhook triggers, for a person; never created
    report: ConversionReport
