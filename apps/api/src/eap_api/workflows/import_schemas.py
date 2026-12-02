"""The request bodies of the workflow import routes and tools (docs/workflows/import.md)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from eap_schemas.secrets import SECRET_VALUE_MAX_CHARS


class PreviewImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    content: str  # the file's text; its size is checked by the converter
    format: Literal["n8n", "dify"] | None = None  # absent: detected
    file_name: str | None = Field(default=None, max_length=255)


class SecretChoice(BaseModel):
    """One detected secret a person ticked "save as secret" for."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    key: str = Field(min_length=1, max_length=100)  # the preview's item key
    name: str = Field(min_length=1, max_length=64)  # the secret's name
    reuse: bool = False  # use the stored secret of that name; its value is not changed
    # Typed into the masked input in place of the file's value; absent: the value the preview kept.
    value: SecretStr | None = Field(default=None, min_length=1, max_length=SECRET_VALUE_MAX_CHARS)


class CreateImportRequest(PreviewImportRequest):
    # The person says they may use the file.
    attest: Literal[True]
    # Where the file came from, recorded as given.
    source: str | None = Field(default=None, min_length=1, max_length=2000)
    # The preview's session, which this import ends.
    session_id: str | None = Field(default=None, min_length=1, max_length=64)
    # The secrets to store or reuse (a person only). Every other detected secret stays a placeholder.
    secrets: list[SecretChoice] = Field(default_factory=list, max_length=200)
    # The detected addresses (item keys) that become their input's default.
    email_defaults: list[str] = Field(default_factory=list, max_length=100)


class ResolveImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The person asks for the import to be completed: the Architect may install a catalog MCP server, each install
    # behind a person's approval.
    complete: bool = False
