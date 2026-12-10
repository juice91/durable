"""`kb.document_upload` (tier 2): a Bot proposes adding a document to a knowledge base; the person picks the file (design:
"Studio operations as cards", phase 2).

The Bot never holds the bytes. The card names the knowledge base, the document key and the type; the approver uploads a file
through `POST /attachments` (their own, unsent) and picks it on the card's `file` field. When the card is approved the bytes are
read once and handed to `KnowledgeService.put_document` as the approver, under the knowledge base's own limits, and the
attachment is discarded whatever the outcome."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from eap_api.schemas import MAX_DOCUMENT_TITLE_LENGTH, MAX_MIME_TYPE_LENGTH, DocumentPut
from eap_api.services.errors import InvalidInput
from eap_api.services.operations.card import bounded_name, studio_target
from eap_api.services.operations.files import AttachmentGone
from eap_api.services.operations.registry import Facts, OperationContext, Outcome
from eap_schemas.operations import InputField

UNSUPPORTED_MIME = "unsupported_mime"
ATTACHMENT_NOT_FOUND = "attachment_not_found"
ATTACHMENT_GONE = "attachment_gone"
# What a card takes: PDF, plain text, Markdown and JSON. Plain text and Markdown are one pick for the other.
ACCEPT_BY_TYPE = {
    "application/pdf": ("application/pdf",),
    "text/plain": ("text/plain", "text/markdown"),
    "text/markdown": ("text/plain", "text/markdown"),
    "application/json": ("application/json",),
}


class KbDocumentUploadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kb_id: Annotated[str, Field(min_length=1, max_length=64)]
    document_key: Annotated[str, Field(min_length=1, max_length=300)]
    title: Annotated[str | None, Field(max_length=MAX_DOCUMENT_TITLE_LENGTH)] = None
    mime_type: Annotated[str, Field(min_length=1, max_length=MAX_MIME_TYPE_LENGTH)]
    source_url: Annotated[str | None, Field(max_length=2048)] = None
    metadata: dict[str, Any] | None = None


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MiB" if size >= 1024 * 1024 else f"{size // 1024} KiB"


def _checked_extras(args: KbDocumentUploadArgs) -> None:
    """The title, source URL and metadata are `DocumentPut`'s to judge (the words name a field, never its text)."""
    try:
        DocumentPut(title=args.title, content="x", mime_type=args.mime_type, source_url=args.source_url, metadata=args.metadata)
    except ValidationError as exc:
        fields = ", ".join(sorted({str(e["loc"][0]) for e in exc.errors(include_input=False) if e["loc"]})) or "a field"
        raise InvalidInput(f"{fields} is not valid", code="invalid_arguments") from None


class KbDocumentUpload:
    id = "kb.document_upload"
    tier = 2
    summary = (
        "Add or replace one document in a knowledge base (PDF, plain text, Markdown or JSON). You give the key, the type and "
        "optionally a title; the person picks the file when they approve, so you never send its content."
    )
    args = KbDocumentUploadArgs
    inputs: tuple = ()  # the one `file` field is this card's own (its limit depends on the type)
    self_only = False

    def _preview(self, ctx: OperationContext, args: KbDocumentUploadArgs) -> dict[str, Any]:
        _checked_extras(args)
        found = ctx.services.knowledge().upload_preview(ctx.tenant_id, args.kb_id, args.document_key, args.mime_type)
        if found["mime_type"] not in ACCEPT_BY_TYPE:
            raise InvalidInput(
                "this card takes PDF, plain text, Markdown or JSON: " + ", ".join(sorted(ACCEPT_BY_TYPE)), code=UNSUPPORTED_MIME)
        return found

    def _field(self, ctx: OperationContext, found: dict[str, Any]) -> InputField:
        limit = min(ctx.services.files().max_bytes(), int(found["max_bytes"]))
        return InputField(
            name="file", kind="file", label="File to upload", accept=ACCEPT_BY_TYPE[found["mime_type"]], max_bytes=limit)

    def describe(self, ctx: OperationContext, args: KbDocumentUploadArgs) -> Facts:
        found = self._preview(ctx, args)
        field = self._field(ctx, found)
        kb_name, key = bounded_name(found["kb_name"]), bounded_name(args.document_key)
        version = found["latest_version"]
        effects = [
            f"reads the file you pick (up to {_megabytes(field.max_bytes or 0)}) and stores it as '{key}' as {found['mime_type']}",
            "starts an ingest run: embedding the document costs model calls",
            "creates the document" if version is None else f"replaces '{key}' (now version {version}) with a new version",
        ]
        warnings = []
        if found["at_document_cap"]:
            warnings.append(f"the knowledge base holds {found['max_documents']} documents, the most it may: a new one is refused")
        return Facts(
            title=f"Add document '{key}' to knowledge base '{kb_name}'",
            target=studio_target("knowledge_base", args.kb_id, kb_name),
            effects=tuple(effects),
            warnings=tuple(warnings),
            undo="delete the document or upload the earlier file again",
            needs=("edit on the knowledge base",),
            inputs=(field,),
        )

    def subject(self, ctx: OperationContext, args: KbDocumentUploadArgs) -> dict[str, Any]:
        found = ctx.services.knowledge().upload_preview(ctx.tenant_id, args.kb_id, args.document_key, args.mime_type)
        return {
            "kb_id": args.kb_id, "document_key": args.document_key, "latest_version": found["latest_version"],
            "mime_type": found["mime_type"],
        }

    def authorize(self, ctx: OperationContext, args: KbDocumentUploadArgs) -> None:
        ctx.access.require("edit", "knowledge_base", args.kb_id)

    def validate_input(self, ctx: OperationContext, field: InputField, value: str) -> None:
        """The pick is the approver's own unsent attachment, of an accepted type and size, whose bytes are there."""
        files = ctx.services.files()
        meta = files.meta(ctx.tenant_id, value, ctx.access.principal.subject)
        if meta is None:
            raise InvalidInput("it is not a file you uploaded, or it was already sent in a message", code=ATTACHMENT_NOT_FOUND)
        if meta.media_type not in field.accept:
            raise InvalidInput(f"its type is not accepted here (accepted: {', '.join(field.accept)})", code="unsupported_media")
        if meta.size < 1:
            raise InvalidInput("it is empty", code="empty_file")
        if field.max_bytes is not None and meta.size > field.max_bytes:
            raise InvalidInput(f"it is larger than the {_megabytes(field.max_bytes)} this card takes", code="file_too_large")
        if not files.present(meta):
            raise InvalidInput("its file is no longer available; upload it again", code=ATTACHMENT_GONE)

    def execute(self, ctx: OperationContext, actor: str, args: KbDocumentUploadArgs, inputs: Mapping[str, Any]) -> Outcome:
        files = ctx.services.files()
        meta = files.meta(ctx.tenant_id, inputs["file"], actor)
        if meta is None:
            return Outcome("failed", ATTACHMENT_NOT_FOUND, "The file is not one you uploaded, or it was sent in a message.")
        try:
            try:
                data = files.read(meta)
            except AttachmentGone:
                return Outcome("failed", ATTACHMENT_GONE, "The file is no longer available; upload it again.")
            if meta.media_type == "application/pdf":
                fields: dict[str, Any] = {"content_base64": base64.b64encode(data).decode("ascii")}
            else:
                try:
                    fields = {"content": data.decode("utf-8")}
                except UnicodeDecodeError:
                    return Outcome("failed", "unsupported_content", "The file is not UTF-8 text.")
            body = DocumentPut(
                title=args.title, mime_type=args.mime_type, source_url=args.source_url, metadata=args.metadata, **fields)
            done = ctx.services.knowledge().put_document(ctx.tenant_id, args.kb_id, args.document_key, body, len(data))
        finally:
            files.discard(ctx.tenant_id, meta.id, actor)
        ids: dict[str, str | int] = {"document_key": args.document_key}
        if done.get("run_id"):
            ids["run_id"] = str(done["run_id"])
        if done.get("unchanged"):
            return Outcome("succeeded", None, "The knowledge base holds this content already: nothing changed and no run started.", ids)
        return Outcome("succeeded", None, "The document is stored and its ingest has started.", ids)


__all__ = ["KbDocumentUpload", "KbDocumentUploadArgs"]
