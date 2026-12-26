"""Platform tools (RAG and memory milestone, RM.11; RM.12 adds `update_working_memory`, built in
eap_worker.memory).

Platform tools are added to a run by the platform, never listed in `AgentSpec.tools`. They live in
`PlatformToolset`, the third member of the run's `RunToolset` (eap_worker.mcp), and only for a spec
that uses them: a spec without `knowledge_bases` and without a memory turn's writable working memory gets
`platform_toolset_for_run(...) is None`, so its toolset and its DBOS step sequence are exactly what
they were before platform tools existed.

`retrieve` (present when the spec attaches knowledge bases):

- The model sees `retrieve(search_query: str, knowledge_base: str | None = None)`, where
  `knowledge_base` is an enum of the attached knowledge bases' names, and a description listing
  their names and descriptions. The names are read inside the `get_tools` step (a DBOS step, so its
  output is recorded and a replay never reads them again); the recorded definition carries the
  name -> id map in its metadata, so the call step resolves the name the model saw even if the
  knowledge base was renamed meanwhile. Rebuilding the tool for the call step does no I/O.
- Filters, top_k and min_score come ONLY from the spec's `KnowledgeBaseRef`s; the tenant ONLY from
  the run's deps. The model chooses the query and, at most, one of the attached names.
- Searched knowledge bases = the spec's ids (or the named one) ∩ the tenant's existing ids, read at
  call time. None left: a model-visible tool error ("... no longer exists"), never a crash.
- References are grouped by the knowledge base's embedding model (one query embedding per model)
  and then by (filter, top_k, min_score) (one `KnowledgeStore.search` per group). The merged hits
  are ordered by score and cut at the largest top_k of the searched references.
- Embedding usage: request key `embed:retrieve:{tool_call_id}` when the call searches one embedding
  model; with several, each model's key is `embed:retrieve:{tool_call_id}:{model_id}` (models in
  sorted order). The suffix is the model's own id, never its position, so a knowledge base deleted
  or reindexed between a crash and the re-execution cannot move one model's usage onto another's
  key. Each is written with its
  `embedding` event in one transaction (`record_embedding`), so a re-executed call step records it
  once. Retryable provider errors are retried inside the call (read-only, so harmless); any failure
  left becomes a fixed model-visible tool error, logged with a code only.
- Sources are numbered across the whole run (turn), not per call: a call's sources continue from
  the sources the run's earlier retrieve calls returned (retrieve_offset, from the run's own
  messages and, for earlier calls of the same model response, the RetrieveTally the workflow-side
  RetrieveNumbering capability fills from each call's checkpointed result). So when the model makes
  several retrieve calls in one turn (in parallel or one after another), every `[n]` names exactly
  one source, and each structured source carries `numbering: "run"`.
- The result is at most MAX_RETRIEVE_RESULT_BYTES (24 KiB) of numbered sources,
  `[n] {title} — {anchor_url or "kb:{document_key}"}` each followed by the section text with every
  line quoted as `> ...` (so retrieved text cannot forge a `[n] ... — url` header), then the
  fixed RETRIEVE_INSTRUCTION. Structured sources `{n, numbering: "run", title, url, ref, kb_id, document_id,
  document_key, chunk_id, doc_version, score}` travel in the ToolReturn's metadata (not sent to the
  model); the workflow copies them into the `tool_result` event as `sources`.
- Images (docs/knowledge/images.md): where a searched knowledge base has image chunks, at most a
  quarter of the results (at least 1) are images, each picture once. An image source shows its
  caption and the authorised link `/api/v1/knowledge-bases/{id}/images/{sha256}`, and its record
  adds `kind: "image"` and `image`. A run whose model EAP_VISION_MODELS lists is also offered
  `view_knowledge_image(image)`, which attaches such a picture to the conversation; the run's
  stored messages keep a note instead of the bytes (strip_knowledge_images).
- The tool is read-only: the call step's result is checkpointed by DBOS, so a replay returns the
  identical result; a re-executed step searches again. The crash point `after_tool_call` (crash.py)
  also fires here, after the search and before that checkpoint.

`knowledge.search` (hidden; eap_schemas.tools.KNOWLEDGE_SEARCH_DECLARATION) runs the same search for
one knowledge base in a tool run (the knowledge base search tester, POST
/knowledge-bases/{id}/search). It is registered in the worker's registry by
`register_platform_tools` and refused in an agent spec's tools (`check_no_hidden_tools`).

Privacy: queries and section text never go to logs or spans from here (logs carry counts and ids);
Pydantic AI's instrumentation is configured with include_content=False (eap_observability).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import Field
from pydantic_ai import BinaryContent, RunContext, ToolFailed
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, ToolReturn, ToolReturnPart
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_core import SchemaValidator, core_schema

from eap_observability import log_failure
from eap_run_store import KnowledgeStore, MemoryStore, SearchHit, SearchResult
from eap_runtime import RunDeps, ToolRegistry, UnknownToolError
from eap_schemas import AgentSpec, EmbeddingDimensionMismatch, EmbeddingModelNotAllowed, KnowledgeBaseNotFound
from eap_schemas import settings as platform_settings
from eap_schemas.embedding_policy import model_listed
from eap_schemas.knowledge import (
    CHUNK_KIND_IMAGE,
    IMAGE_SHA256_PATTERN,
    MAX_IMAGE_BYTES,
    MAX_RETRIEVE_RESULT_BYTES,
    RESERVED_METADATA_KEY,
    image_blob_key,
    image_path,
)
from eap_schemas.tools import (
    HIDDEN_TOOL_DECLARATIONS,
    KNOWLEDGE_SEARCH_DECLARATION,
    MAX_SEARCH_QUERY_CHARS,
    RETRIEVE_TOOL_NAME,
    SHARED_MEMORY_SEARCH_DECLARATION,
    TOOL_DECLARATIONS,
    VIEW_KNOWLEDGE_IMAGE_TOOL_NAME,
)
from eap_worker.crash import crash_point
from eap_worker.embeddings import EmbeddingCall, embed_query, is_retryable, record_embedding
from eap_worker.runtime import RetrieveTally

log = logging.getLogger("eap_worker.platform_tools")

HIDDEN_TOOL_IDS: frozenset[str] = frozenset(HIDDEN_TOOL_DECLARATIONS)

RETRIEVE_INSTRUCTION = (
    "Cite every source you use by its number in square brackets, e.g. [1], together with its URL. "
    "Use only these sources for facts from the knowledge base; if they do not answer the question, say so."
)
NO_RESULTS_TEXT = "No matching sections were found in the knowledge base."
KB_GONE_ALL = "The attached knowledge bases no longer exist. Answer without them."
KB_GONE_ONE = "The knowledge base '{name}' no longer exists."
RETRIEVAL_FAILED = "The knowledge base search failed. Details are withheld; answer without it or try again later."
EMBEDDING_NOT_ALLOWED = "The knowledge base search is unavailable: its embedding model is not allowed on this platform."
RETRIEVE_MAX_ARG_RETRIES = 2  # schema (type) errors only: other argument problems are tool errors
EMBED_ATTEMPTS = 3
EMBED_BACKOFF_S = 0.5
# At most one result in this many is an image (and always room for one).
IMAGE_RESULT_SHARE = 4
# The identifier prefix of an attached knowledge base image, by which history drops its bytes.
KB_IMAGE_IDENTIFIER = "kbimg-"
KB_IMAGE_NOTE = "[A knowledge base image was shown here. Call view_knowledge_image again to see it.]"
IMAGE_NOT_FOUND = "No such image in the attached knowledge bases. Pass the image link of a source exactly as shown."
IMAGE_UNAVAILABLE = "The image could not be read. Answer from its caption and cite its link."
MAX_DESCRIPTION_CHARS = 300  # per knowledge base, in the tool description
MAX_SOURCE_TITLE_CHARS = 200
MAX_SEARCH_HIT_CONTENT_CHARS = 4000  # per hit in a knowledge.search result


# ------------------------------------------------------------------------------- the toolset


class PlatformTool:
    """One platform tool of `PlatformToolset`.

    `definition(ctx)` builds the model-visible ToolDefinition; it may read the database because it
    runs only inside the `get_tools` step. Everything else must be I/O-free and work from the
    recorded definition alone: the call step rebuilds the tool with `toolset_tool(...)`."""

    name: str
    max_retries: int = 0
    args_validator: SchemaValidator

    async def definition(self, ctx: RunContext[Any]) -> ToolDefinition | None:  # pragma: no cover - abstract
        """None: the run is not offered this tool."""
        raise NotImplementedError

    def args_check(self, tool_def: ToolDefinition) -> Callable[..., None] | None:
        """An args_validator_func for this definition (ModelRetry before the call), or None.
        Note: DBOSDurability runs a tool with one as an extra `...validate_args` DBOS step, so a
        tool that must add no step checks its arguments inside `call` instead (as retrieve does)."""
        return None

    async def call(self, args: dict[str, Any], ctx: RunContext[Any], tool_def: ToolDefinition) -> Any:  # pragma: no cover
        raise NotImplementedError


class PlatformToolset(AbstractToolset[Any]):
    """The run's platform tools (retrieve; RM.12: update_working_memory). Built without I/O."""

    def __init__(self, tools: Sequence[PlatformTool]) -> None:
        self.tools: dict[str, PlatformTool] = {}
        for tool in tools:
            if tool.name in self.tools:
                raise ValueError(f"platform tool registered twice: {tool.name}")
            self.tools[tool.name] = tool

    @property
    def id(self) -> str | None:
        return None  # always inside the run's DynamicToolset, which carries the durable id

    @property
    def names(self) -> frozenset[str]:
        return frozenset(self.tools)

    def __repr__(self) -> str:
        return f"PlatformToolset(tools={sorted(self.tools)!r})"

    def _toolset_tool(self, tool: PlatformTool, tool_def: ToolDefinition) -> ToolsetTool[Any]:
        return ToolsetTool(
            toolset=self,
            tool_def=tool_def,
            max_retries=tool.max_retries,
            args_validator=tool.args_validator,
            args_validator_func=tool.args_check(tool_def),
        )

    async def get_tools(self, ctx: RunContext[Any]) -> dict[str, ToolsetTool[Any]]:
        defined = {name: await tool.definition(ctx) for name, tool in self.tools.items()}
        return {name: self._toolset_tool(self.tools[name], d) for name, d in defined.items() if d is not None}

    async def get_tool_for_tool_def(self, tool_def: ToolDefinition, ctx: RunContext[Any]) -> ToolsetTool[Any]:
        """Rebuild from the definition the get_tools step recorded: no I/O."""
        tool = self.tools[tool_def.name]  # KeyError: not ours
        return self._toolset_tool(tool, tool_def)

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any]
    ) -> Any:
        return await self.tools[name].call(tool_args, ctx, tool.tool_def)


def platform_toolset_for_run(
    deps: Any,
    *,
    knowledge: Callable[[], KnowledgeStore],
    memory: Callable[[], MemoryStore] | None = None,
) -> PlatformToolset | None:
    """The run's platform toolset, or None when the spec uses no platform tool (then the run's
    toolset is exactly what it was before platform tools existed). No I/O here: it is built inside
    every step that evaluates the toolset factory. `knowledge` / `memory` return the stores (called
    only inside a step).

    The shared memory tools (eap_worker.shared_memory) are added for a spec with `memory.shared`, in
    any run of it, a standalone one too.

    `update_working_memory` (RM.12, eap_worker.memory) is added only when the deps carry a memory
    turn's context (`MemoryWorkerDeps.memory`, from the recorded `eap.load_memory` output) with
    writable working memory and a scope key: never for a spec without memory, a standalone run, a
    `read_only` config, or a resource-scoped note of a conversation without a resource id."""
    from eap_worker.agent_messages import (  # eap_worker.agent_messages imports this module
        AskParentTool,
        ReplyToChildTool,
        SendToChildTool,
    )
    from eap_worker.memory import working_memory_tool  # eap_worker.memory imports this module
    from eap_worker.shared_memory import shared_memory_tools  # eap_worker.shared_memory imports this module

    spec: AgentSpec = deps.spec
    tools: list[PlatformTool] = []
    if spec.knowledge_bases:
        tools.append(RetrieveTool(spec.knowledge_bases, knowledge))
        # Always built (a recorded call must find it); offered only where it can work (its definition).
        tools.append(ViewImageTool(spec.knowledge_bases, knowledge))
    wm_tool = None if getattr(deps, "read_only", False) else working_memory_tool(deps, memory)
    if wm_tool is not None:
        tools.append(wm_tool)
    tools.extend(shared_memory_tools(deps))
    if spec.has_background_agents() and not getattr(deps, "read_only", False):
        tools.append(SendToChildTool())
        tools.append(ReplyToChildTool())
    if getattr(deps, "ask_parent", False) and _free_name(spec, AskParentTool.name):
        tools.append(AskParentTool())
    return PlatformToolset(tools) if tools else None


def _free_name(spec: AgentSpec, name: str) -> bool:
    """No tool the spec names itself already carries `name` (a version published before the name was reserved)."""
    return all(ref.name != name for ref in (*spec.agent_tools, *spec.workflow_tools))


def check_no_hidden_tools(spec: AgentSpec) -> None:
    """Hidden platform tools (knowledge.search) are for tool runs only: an agent spec that lists one
    fails like a spec naming an unknown tool (UnknownToolError, pickle-safe)."""
    for tool_id in spec.tools:
        if tool_id in HIDDEN_TOOL_IDS:
            raise UnknownToolError(tool_id)


# ------------------------------------------------------------------------------- search core


@dataclass(frozen=True)
class SearchTarget:
    """One knowledge base to search with its spec settings (or the tester's)."""

    kb_id: str
    top_k: int
    min_score: float | None = None
    filter: Mapping[str, Any] | None = None


def _filter_key(value: Mapping[str, Any] | None) -> str:
    return json.dumps(
        {k: list(v) if isinstance(v, (list, tuple)) else v for k, v in (value or {}).items()},
        sort_keys=True, separators=(",", ":"),
    )


def image_quota(top_k: int) -> int:
    return max(1, top_k // IMAGE_RESULT_SHARE)


def merge_hits(texts: Iterable[SearchHit], images: Iterable[SearchHit], limit: int) -> list[SearchHit]:
    """At most `limit` hits: the best images (at most image_quota(limit); cross-modal scores run low,
    so they are not ranked against text) and the best text for the rest, in score order."""
    def best(found: Iterable[SearchHit]) -> list[SearchHit]:
        return sorted(found, key=lambda h: (-h.score, h.chunk_id))

    chosen = best(images)[: image_quota(limit)] if limit else []
    return best([*best(texts)[: max(0, limit - len(chosen))], *chosen])


def plan_searches(
    targets: Sequence[SearchTarget], models: Mapping[str, str]
) -> list[tuple[str, list[tuple[SearchTarget, list[str]]]]]:
    """[(embedding_model, [(settings of the group, [kb ids])...])...]: one entry per embedding model
    (sorted by model id), and per model one search per distinct (filter, top_k, min_score). Targets
    whose knowledge base has no model in `models` (deleted) are left out. Deterministic."""
    by_model: dict[str, dict[tuple[str, int, float | None], tuple[SearchTarget, list[str]]]] = {}
    for t in targets:
        model = models.get(t.kb_id)
        if model is None:
            continue
        groups = by_model.setdefault(model, {})
        key = (_filter_key(t.filter), t.top_k, t.min_score)
        if key not in groups:
            groups[key] = (t, [])
        if t.kb_id not in groups[key][1]:
            groups[key][1].append(t.kb_id)
    return [(model, list(by_model[model].values())) for model in sorted(by_model)]


def embedding_request_key(tool_call_id: str, model_id: str | None = None) -> str:
    """`embed:retrieve:{tool_call_id}` for a call that searches one embedding model (`model_id`
    None), else `embed:retrieve:{tool_call_id}:{model_id}`: stable per model, whatever other models
    the call searches or in which order."""
    base = f"embed:retrieve:{tool_call_id}"
    return base if model_id is None else f"{base}:{model_id}"


async def _embed_query_retrying(
    settings: Any, *, tenant_id: str, run_id: str, request_key: str, model_id: str, text: str
) -> EmbeddingCall:
    """embed_query with up to EMBED_ATTEMPTS attempts for retryable errors (the tool step itself is
    not retried by DBOS; the search is read-only, so another attempt is harmless)."""
    for attempt in range(EMBED_ATTEMPTS):
        try:
            return await embed_query(
                settings, tenant_id=tenant_id, run_id=run_id, request_key=request_key, model_id=model_id, text=text
            )
        except Exception as exc:  # noqa: BLE001 - re-raised unless retryable
            if attempt + 1 >= EMBED_ATTEMPTS or not is_retryable(exc):
                raise
            await asyncio.sleep(EMBED_BACKOFF_S * (2**attempt))
    raise AssertionError("unreachable")  # pragma: no cover


async def search_knowledge(
    *,
    settings: Any,
    store: KnowledgeStore,
    event_log: Any,
    tenant_id: str,
    run_id: str,
    tool_call_id: str,
    query: str,
    targets: Sequence[SearchTarget],
    models: Mapping[str, str],
) -> list[SearchHit]:
    """Embed `query` once per embedding model, record each call's usage with its `embedding` event
    (exactly once per request key), search every group, merge by score and cut at the largest top_k
    of the searched targets. `models` maps the live knowledge bases' ids to their embedding model
    (from the tenant's rows: the tenant comes from the caller's trusted deps).

    Reindex race: a knowledge base whose embedding model switches between the caller reading
    `models` and its search would be skipped (its chunks are now under the new model, the query
    vector under the old one). Each search reads the knowledge bases' models in the SAME snapshot
    as the chunks (KnowledgeStore.search_snapshot), which reports such a knowledge base in `moved`;
    those knowledge bases are then searched ONCE more with the query embedded under their new model
    (the vector reused when the call already embedded that model, else a new embedding under the
    request key `embed:retrieve:{tool_call_id}:{model}`, which never collides with the call's
    first keys). A knowledge base that moves again meanwhile is left out (its search is empty), and
    a failed retry (e.g. the new model no longer allowed) keeps the first pass's hits, logged."""
    plan = plan_searches(targets, models)
    hits: dict[str, SearchHit] = {}
    images: dict[str, SearchHit] = {}  # by picture: the same one in two documents is one result
    vectors: dict[str, list[float]] = {}
    limit = 0
    several = len(plan) > 1

    async def vector_for(model: str, key_model: str | None) -> list[float]:
        if model not in vectors:
            call = await _embed_query_retrying(
                settings, tenant_id=tenant_id, run_id=run_id,
                request_key=embedding_request_key(tool_call_id, key_model), model_id=model, text=query,
            )
            await asyncio.to_thread(record_embedding, event_log, tenant_id, run_id, call)
            vectors[model] = list(call.vector)
        return vectors[model]

    async def search_groups(model: str, groups: list[tuple[SearchTarget, list[str]]], vector: list[float]) -> dict[str, str]:
        """Search each group under `model`; merge the hits; return the knowledge bases that moved."""
        nonlocal limit
        moved_now: dict[str, str] = {}
        for settings_of, kb_ids in groups:
            limit = max(limit, settings_of.top_k)
            result: SearchResult = await asyncio.to_thread(
                store.search_snapshot, tenant_id, kb_ids, vector, embedding_model=model,
                top_k=settings_of.top_k, min_score=settings_of.min_score,
                metadata_filter=dict(settings_of.filter) if settings_of.filter else None,
                images_top_k=image_quota(settings_of.top_k),
            )
            for hit in result.hits:
                if hit.chunk_id not in hits or hits[hit.chunk_id].score < hit.score:
                    hits[hit.chunk_id] = hit
            for hit in result.images:
                picture = str((hit.image or {}).get("sha256"))
                if picture not in images or images[picture].score < hit.score:
                    images[picture] = hit
            moved_now.update(result.moved)
        return moved_now

    moved: dict[str, str] = {}
    for model, groups in plan:
        moved.update(await search_groups(model, groups, await vector_for(model, model if several else None)))
    if moved:
        log.info(
            "retrieve run=%s tool_call=%s knowledge_bases_moved=%d: searched again under their new embedding model",
            run_id, tool_call_id, len(moved),
        )
        for model, groups in plan_searches([t for t in targets if t.kb_id in moved], moved):
            # Best effort, always under the model-suffixed key: a failure keeps the first pass's hits.
            try:
                await search_groups(model, groups, await vector_for(model, model))
            except Exception as exc:  # noqa: BLE001 - logged with a code only
                log_failure(log, "retrieve retry under the new embedding model failed", exc,
                            code=_failure_message(exc)[0], run_id=run_id, tenant_id=tenant_id)
    return merge_hits(hits.values(), images.values(), limit)


# ------------------------------------------------------------------------------- formatting


def _one_line(text: str | None, limit: int) -> str:
    return " ".join((text or "").split())[:limit]


def source_title(hit: SearchHit) -> str:
    return _one_line(hit.title or hit.document_title or hit.document_key, MAX_SOURCE_TITLE_CHARS) or "Untitled"


def source_ref(hit: SearchHit) -> str:
    """The citation target: the section's anchor URL, else `kb:{document_key}`."""
    return hit.anchor_url or f"kb:{hit.document_key}"


def _cut_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    return data[:max_bytes].decode("utf-8", errors="ignore")


def quote_section(content: str) -> str:
    """Section text with every line prefixed `> `, so no line of retrieved (tenant-uploaded) text can
    start like a source header `[n] ... — url` and forge a citation. The structured sources stay
    authoritative: clients link `[n]` from `sources[n]`, never from a URL in the model's text.

    Lines are split on every line boundary str.splitlines knows (\\r\\n, \\n, \\r, \\v, \\f,
    \\x1c-\\x1e, \\x85, U+2028, U+2029), not only \\n, so no renderer or model can see a line that
    starts unquoted; the output uses \\n only."""
    return "\n".join("> " + line for line in _LINE_BREAKS.split(content))


# str.splitlines' boundaries, as a split (a trailing break still yields a final empty line).
_LINE_BREAKS = re.compile("\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")


# `numbering` of a structured source: its `n` is unique across the whole run (turn), continuing
# from the sources earlier retrieve calls of the run returned. Sources without it (runs recorded
# before) number each call from 1.
SOURCE_NUMBERING = "run"


def source_pages(hit: SearchHit) -> dict[str, int]:
    """`page` and `page_end` of a PDF section, from its chunk's `metadata.eap` (RAG P1): each only when
    it is a positive integer, and `page_end` only when it is after `page`. Empty for other chunks, so
    their source shape is unchanged."""
    eap = hit.metadata.get(RESERVED_METADATA_KEY) if isinstance(hit.metadata, dict) else None
    if not isinstance(eap, dict):
        return {}
    page, end = eap.get("page"), eap.get("page_end")

    def positive(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value >= 1

    if not positive(page):
        return {}
    return {"page": page, "page_end": end} if positive(end) and end > page else {"page": page}


def source_record(n: int, hit: SearchHit, *, run_numbered: bool = True) -> dict[str, Any]:
    """The structured source of `[n]` (tool_result event `sources`; no section text). `n` is the
    number the model sees, unique across the run (`numbering: "run"`; left out for the search
    tester's single search, `run_numbered=False`). A PDF section adds `page` (and `page_end` when it
    spans pages), from `source_pages`."""
    record: dict[str, Any] = {"n": n}
    if run_numbered:
        record["numbering"] = SOURCE_NUMBERING
    return record | {
        "title": source_title(hit),
        "url": hit.anchor_url,
        "ref": source_ref(hit),
        "kb_id": hit.kb_id,
        "document_id": hit.document_id,
        "document_key": hit.document_key,
        "chunk_id": hit.chunk_id,
        "doc_version": hit.doc_version,
        "score": round(hit.score, 6),
    } | source_pages(hit) | source_image(hit)


def source_image(hit: SearchHit) -> dict[str, Any]:
    """`kind` and `image` of an image source (its authorised link, size and caption); empty for a text
    source, so its shape is unchanged."""
    if hit.kind != CHUNK_KIND_IMAGE or not hit.image:
        return {}
    return {
        "kind": CHUNK_KIND_IMAGE,
        "image": {
            "sha256": hit.image["sha256"],
            "url": image_path(hit.kb_id, hit.image["sha256"]),
            "media_type": hit.image["media_type"],
            "width": hit.image["width"],
            "height": hit.image["height"],
            "caption": hit.image.get("caption"),
        },
    }


def _body(hit: SearchHit) -> str:
    """A source's quoted text: the section, or an image's caption and link."""
    image = source_image(hit).get("image")
    if image is None:
        return quote_section(hit.content)
    page = source_pages(hit).get("page")
    heading = f"[Image on page {page}]" if page else "[Image]"
    return quote_section(f"{heading} {hit.content}\nImage: {image['url']}")


def format_results(
    hits: Sequence[SearchHit], max_bytes: int = MAX_RETRIEVE_RESULT_BYTES, *, offset: int = 0
) -> tuple[str, list[dict[str, Any]]]:
    """(model-visible text, structured sources). At most `max_bytes` UTF-8 bytes in total: numbered
    sources in score order, numbered from `offset + 1` (the sources earlier retrieve calls of the
    run returned, retrieve_offset: numbers are unique across the run), each `[n] {title} — {ref}`
    and its section text quoted line by line
    with `> ` (quote_section: retrieved text cannot forge a source header), then the fixed
    instruction. A source that does not fit whole is cut (with `…`) when there is useful room, and
    nothing after it is included. No hits: NO_RESULTS_TEXT and no sources."""
    if not hits:
        return NO_RESULTS_TEXT, []
    suffix = "\n\n" + RETRIEVE_INSTRUCTION
    budget = max_bytes - len(suffix.encode("utf-8"))
    blocks: list[str] = []
    sources: list[dict[str, Any]] = []
    used = 0
    # Image sources are short and come last in score order: their room is set aside first, so long
    # sections cannot push every picture out of the result.
    held = sum(
        len(f"[00] {source_title(h)} — {source_ref(h)}\n{_body(h)}".encode("utf-8")) + 2
        for h in hits if h.kind == CHUNK_KIND_IMAGE
    )
    images = [h for h in hits if h.kind == CHUNK_KIND_IMAGE]
    texts = [h for h in hits if h.kind != CHUNK_KIND_IMAGE]
    for group, limit in ((texts, budget - held), (images, budget)):
        for hit in group:
            n = offset + len(blocks) + 1
            head = f"[{n}] {source_title(hit)} — {source_ref(hit)}\n"
            sep = 2 if blocks else 0
            body = _body(hit)
            block = head + body
            size = len(block.encode("utf-8")) + sep
            if used + size <= limit:
                blocks.append(block)
                sources.append(source_record(n, hit))
                used += size
                continue
            room = limit - used - sep - len(head.encode("utf-8")) - len("…".encode("utf-8"))
            if hit.kind != CHUNK_KIND_IMAGE and (room >= 200 or (not blocks and room > 0)):
                blocks.append(head + _cut_utf8(body, room) + "…")
                sources.append(source_record(n, hit))
                used += sep + len(blocks[-1].encode("utf-8"))
            break
    if not blocks:  # pragma: no cover - only with an absurdly small max_bytes
        return NO_RESULTS_TEXT, []
    text = "\n\n".join(blocks) + suffix
    assert len(text.encode("utf-8")) <= max_bytes
    return text, sources


# ------------------------------------------------------------------------------- run-wide numbering


def retrieve_tally(deps: Any) -> RetrieveTally | None:
    tally = getattr(deps, "retrieve_tally", None)
    return tally if isinstance(tally, RetrieveTally) else None


def source_count(result: Any) -> int:
    """The number of structured sources in a retrieve result (a ToolReturn, or a ToolReturnPart of
    the run's messages); 0 for an error, a retry or anything else."""
    if isinstance(result, ToolReturnPart):
        if result.outcome != "success":
            return 0
        metadata = result.metadata
    elif isinstance(result, ToolReturn):
        metadata = result.metadata
    else:
        return 0
    sources = metadata.get("sources") if isinstance(metadata, dict) else None
    return len(sources) if isinstance(sources, list) else 0


def retrieve_offset(
    messages: Sequence[ModelMessage], run_id: str | None, tool_call_id: str | None, tally: RetrieveTally | None
) -> int:
    """The number of sources the run's retrieve calls BEFORE `tool_call_id` returned: the call's
    sources are numbered from this + 1, so every `[n]` is unique across the run (turn).

    Deterministic, from checkpointed data only: the run's own messages (`run_id`: pydantic-ai's
    run id, derived from the DBOS workflow, so earlier turns' history never counts), walked in call
    order (each model response's retrieve calls, in the response's order: the agent runs them
    sequentially). A call whose result is in the messages counts its ToolReturnPart's sources; an
    earlier call of the current response, whose result is not in the messages yet, counts the
    tally's entry (its checkpointed result). A call missing from both (not expected) counts 0 and
    is logged. `tool_call_id` not found: every retrieve call of the run counts."""
    own = [m for m in messages if run_id is None or getattr(m, "run_id", None) == run_id]
    returned: dict[str, int] = {}
    for message in own:
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, ToolReturnPart) and part.tool_name == RETRIEVE_TOOL_NAME:
                    returned[part.tool_call_id] = source_count(part)
    total = 0
    for message in own:
        if not isinstance(message, ModelResponse):
            continue
        for part in message.parts:
            if not isinstance(part, ToolCallPart) or part.tool_name != RETRIEVE_TOOL_NAME:
                continue
            if part.tool_call_id == tool_call_id:
                return total
            if part.tool_call_id in returned:
                total += returned[part.tool_call_id]
            elif tally is not None and part.tool_call_id in tally.counts:
                total += tally.counts[part.tool_call_id]
            else:
                log.warning("retrieve numbering: no result recorded for an earlier call %s", part.tool_call_id)
    return total


@dataclass
class RetrieveNumbering(AbstractCapability[Any]):
    """Records each retrieve call's source count in the run's RetrieveTally (see there). Its hook
    wraps the tool execution in the WORKFLOW, around the DBOS call_tool step, so it adds no step
    and also sees the checkpointed result when the step is replayed."""

    async def wrap_tool_execute(self, ctx: RunContext[Any], *, call: ToolCallPart, tool_def: ToolDefinition, args: Any, handler: Any) -> Any:
        if call.tool_name != RETRIEVE_TOOL_NAME:
            return await handler(args)
        tally = retrieve_tally(ctx.deps)
        try:
            result = await handler(args)
        except BaseException:
            if tally is not None:
                tally.counts.setdefault(call.tool_call_id, 0)
            raise
        if tally is not None:
            tally.counts[call.tool_call_id] = source_count(result)
        return result

    @classmethod
    def get_serialization_name(cls) -> str | None:
        return None


# ------------------------------------------------------------------------------- retrieve


_RETRIEVE_ARGS = SchemaValidator(
    core_schema.typed_dict_schema(
        {
            "search_query": core_schema.typed_dict_field(core_schema.str_schema()),
            "knowledge_base": core_schema.typed_dict_field(
                core_schema.nullable_schema(core_schema.str_schema()), required=False
            ),
        },
        extra_behavior="forbid",
    )
)


def _failure_message(exc: BaseException) -> tuple[str, str]:
    """(log code, model-visible message) for a failed search. Never exception text."""
    if isinstance(exc, EmbeddingModelNotAllowed):
        return "embedding_model_not_allowed", EMBEDDING_NOT_ALLOWED
    if isinstance(exc, EmbeddingDimensionMismatch):
        return "embedding_dimension_mismatch", RETRIEVAL_FAILED
    code = getattr(exc, "code", None)
    return (code if isinstance(code, str) else "retrieval_failed"), RETRIEVAL_FAILED


class RetrieveTool(PlatformTool):
    """`retrieve(search_query, knowledge_base=None)` over the spec's knowledge bases."""

    name = RETRIEVE_TOOL_NAME
    max_retries = RETRIEVE_MAX_ARG_RETRIES
    args_validator = _RETRIEVE_ARGS

    def __init__(self, refs: Sequence[Any], knowledge: Callable[[], KnowledgeStore]) -> None:
        self.refs = tuple(refs)  # KnowledgeBaseRef, in spec order
        self._knowledge = knowledge

    async def definition(self, ctx: RunContext[Any]) -> ToolDefinition:
        store = self._knowledge()
        kbs = await asyncio.to_thread(store.get_knowledge_bases, ctx.deps.tenant_id, [r.id for r in self.refs])
        return retrieve_definition(kbs)

    @staticmethod
    def argument_problem(args: Mapping[str, Any], tool_def: ToolDefinition) -> str | None:
        """A model-visible message for arguments the schema accepts but the tool cannot use, else
        None. Checked inside the call (not as an args_validator_func, which DBOSDurability runs as an
        extra `validate_args` step: retrieval must add no step), answered as a final tool error
        before anything is embedded or searched; the model may simply call again."""
        query = args.get("search_query") or ""
        if not query.strip():
            return "search_query must not be empty."
        if len(query) > MAX_SEARCH_QUERY_CHARS:
            return f"search_query must be at most {MAX_SEARCH_QUERY_CHARS} characters."
        name = args.get("knowledge_base")
        names = list(((tool_def.metadata or {}).get("knowledge_bases") or {}).keys())
        if name is not None and name not in names:
            choices = ", ".join(repr(n) for n in names) or "none"
            return f"knowledge_base must be one of {choices}, or omitted to search all of them."
        return None

    async def call(self, args: dict[str, Any], ctx: RunContext[Any], tool_def: ToolDefinition) -> Any:
        from eap_worker.runtime import get_runtime  # runtime imports this module (registration)

        if ctx.tool_call_id is None:
            raise ValueError("tool_call_id is required for retrieve")
        problem = self.argument_problem(args, tool_def)
        if problem is not None:
            raise ToolFailed(problem)
        deps = ctx.deps
        tenant_id: str = deps.tenant_id  # trusted: never a model argument
        run_id = str(deps.run_id)
        query: str = args["search_query"]
        name: str | None = args.get("knowledge_base")
        refs = self.refs
        if name is not None:
            kb_id = ((tool_def.metadata or {}).get("knowledge_bases") or {}).get(name)
            refs = tuple(r for r in self.refs if r.id == kb_id)
            if not refs:  # pragma: no cover - argument_problem refuses names this run did not offer
                raise ToolFailed(KB_GONE_ONE.format(name=_one_line(name, 100)))
        rt = get_runtime()
        store = self._knowledge()
        live = await asyncio.to_thread(store.get_knowledge_bases, tenant_id, [r.id for r in refs])
        models = {kb["id"]: kb["embedding_model"] for kb in live}
        if not models:
            raise ToolFailed(KB_GONE_ONE.format(name=_one_line(name, 100)) if name is not None else KB_GONE_ALL)
        targets = [SearchTarget(r.id, r.top_k, r.min_score, r.filter) for r in refs if r.id in models]
        try:
            hits = await search_knowledge(
                settings=rt.settings, store=store, event_log=rt.event_log, tenant_id=tenant_id, run_id=run_id,
                tool_call_id=ctx.tool_call_id, query=query, targets=targets, models=models,
            )
        except Exception as exc:  # noqa: BLE001 - a model-visible error, never exception text
            code, message = _failure_message(exc)
            log_failure(log, "retrieve failed", exc, code=code, run_id=run_id, tenant_id=tenant_id)
            raise ToolFailed(message) from None
        offset = retrieve_offset(ctx.messages, ctx.run_id, ctx.tool_call_id, retrieve_tally(deps))
        text, sources = format_results(hits, offset=offset)
        # Crash-injection tests: the query was embedded (its usage recorded) and searched, and the
        # call step's result is not yet checkpointed; recovery re-executes the step. Filtered by
        # EAP_CRASH_EVENT_KEY against `retrieve:offset:{offset}` (`retrieve:offset:[1-9]*`: a call
        # after the run's first sources, e.g. the second call of a parallel batch).
        crash_point("after_tool_call", event_key=f"retrieve:offset:{offset}")
        log.info(
            "retrieve run=%s tool_call=%s knowledge_bases=%d hits=%d sources=%d first_n=%d bytes=%d",
            run_id, ctx.tool_call_id, len(targets), len(hits), len(sources), offset + 1, len(text.encode("utf-8")),
        )
        return ToolReturn(return_value=text, metadata={"sources": sources})


# ------------------------------------------------------------------------------- view_knowledge_image


_VIEW_ARGS = SchemaValidator(
    core_schema.typed_dict_schema(
        {"image": core_schema.typed_dict_field(core_schema.str_schema())}, extra_behavior="forbid"
    )
)
_IMAGE_REF = re.compile(
    r"^(?:/api/v1/knowledge-bases/(?P<kb>[0-9a-fA-F-]{36})/images/)?(?P<sha>" + IMAGE_SHA256_PATTERN[1:-1] + r")$"
)


def can_view_images(model_id: str) -> bool:
    return model_listed(platform_settings.get("EAP_VISION_MODELS"), model_id)


class ViewImageTool(PlatformTool):
    """`view_knowledge_image(image)`: one image source of the spec's knowledge bases, attached for the
    model to look at. Offered only to a run whose model takes images (EAP_VISION_MODELS) and whose
    knowledge bases have some."""

    name = VIEW_KNOWLEDGE_IMAGE_TOOL_NAME
    max_retries = RETRIEVE_MAX_ARG_RETRIES
    args_validator = _VIEW_ARGS

    def __init__(self, refs: Sequence[Any], knowledge: Callable[[], KnowledgeStore]) -> None:
        self.refs = tuple(refs)
        self._knowledge = knowledge

    async def definition(self, ctx: RunContext[Any]) -> ToolDefinition | None:
        if not can_view_images(getattr(ctx.deps, "model_id", "")):
            return None
        store = self._knowledge()
        if not await asyncio.to_thread(store.has_image_chunks, ctx.deps.tenant_id, [r.id for r in self.refs]):
            return None
        return ToolDefinition(
            name=VIEW_KNOWLEDGE_IMAGE_TOOL_NAME,
            description=(
                "Look at an image that retrieve returned (a figure, diagram or page of a document). Use it when "
                "the caption is not enough to answer. Cite the image's source number as usual."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {"image": {"type": "string", "description": "The image link of a source, as shown."}},
                "required": ["image"],
                "additionalProperties": False,
            },
        )

    async def call(self, args: dict[str, Any], ctx: RunContext[Any], tool_def: ToolDefinition) -> Any:
        from eap_worker.attachments import blob_store

        match = _IMAGE_REF.match(str(args.get("image") or "").strip())
        allowed = [r.id for r in self.refs]
        if match is not None and match["kb"] is not None:
            allowed = [i for i in allowed if i == match["kb"].lower()]
        tenant_id: str = ctx.deps.tenant_id  # trusted: never a model argument
        found = None
        if match is not None and allowed:
            found = await asyncio.to_thread(self._knowledge().find_image, tenant_id, allowed, match["sha"])
        if found is None:
            raise ToolFailed(IMAGE_NOT_FOUND)
        image = found["image"]
        try:
            data = bytearray()
            async for part in blob_store().open(image_blob_key(tenant_id, found["kb_id"], image["sha256"])):
                data += part
                if len(data) > MAX_IMAGE_BYTES:
                    raise ValueError("the stored image is over the byte cap")
        except Exception as exc:  # noqa: BLE001 - a model-visible error, never exception text
            log_failure(log, "view_knowledge_image failed", exc, code="image_unavailable",
                        run_id=str(ctx.deps.run_id), tenant_id=tenant_id)
            raise ToolFailed(IMAGE_UNAVAILABLE) from None
        title = _one_line(found["document_title"] or found["document_key"], MAX_SOURCE_TITLE_CHARS)
        caption = _one_line(image.get("caption"), MAX_DESCRIPTION_CHARS)
        return ToolReturn(
            return_value=f"Attached the image from {title}, page {image['page']}." + (f" {caption}" if caption else ""),
            content=[BinaryContent(
                data=bytes(data), media_type=image["media_type"],
                identifier=f"{KB_IMAGE_IDENTIFIER}{image['sha256'][:16]}",
            )],
        )


def strip_knowledge_images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A run's new messages (JSON) with every attached knowledge base image replaced by a note: the
    bytes live in the blob store, never in Postgres. Pure."""
    def clean(item: Any) -> Any:
        if (
            isinstance(item, dict) and item.get("kind") == "binary"
            and str(item.get("identifier", "")).startswith(KB_IMAGE_IDENTIFIER)
        ):
            return KB_IMAGE_NOTE
        return item

    out: list[dict[str, Any]] = []
    for message in messages:
        parts = message.get("parts") if isinstance(message, dict) else None
        if message.get("kind") != "request" or not isinstance(parts, list):
            out.append(message)
            continue
        out.append({**message, "parts": [
            {**part, "content": [clean(item) for item in part["content"]]}
            if isinstance(part, dict) and isinstance(part.get("content"), list) else part
            for part in parts
        ]})
    return out


def retrieve_definition(kbs: Sequence[Mapping[str, Any]]) -> ToolDefinition:
    """The model-visible definition for the tenant's live knowledge bases among the spec's (in spec
    order). With none left the tool is still offered without a `knowledge_base` parameter: its call
    then answers the clear "no longer exist" error."""
    names = [str(kb["name"]) for kb in kbs]
    lines = [
        f"- {_one_line(kb['name'], 100)}: {_one_line(kb.get('description'), MAX_DESCRIPTION_CHARS) or 'no description'}"
        for kb in kbs
    ]
    description = (
        "Search the knowledge bases attached to this agent and return the most relevant sections as "
        "numbered sources [n], each with its title and URL. Use it before answering questions that "
        "these knowledge bases cover, and cite the sources you use."
    )
    description += "\n\nKnowledge bases:\n" + "\n".join(lines) if lines else "\n\nNone of the attached knowledge bases exists any more."
    properties: dict[str, Any] = {
        "search_query": {
            "type": "string",
            "description": "What to search for, as a natural-language query.",
        }
    }
    if names:
        properties["knowledge_base"] = {
            "anyOf": [{"type": "string", "enum": names}, {"type": "null"}],
            "default": None,
            "description": "Search only this knowledge base. Omit to search all of them.",
        }
    return ToolDefinition(
        name=RETRIEVE_TOOL_NAME,
        description=description,
        parameters_json_schema={
            "type": "object",
            "properties": properties,
            "required": ["search_query"],
            "additionalProperties": False,
        },
        metadata={"knowledge_bases": {str(kb["name"]): str(kb["id"]) for kb in kbs}},
    )


# ------------------------------------------------------------------------------- knowledge.search


async def knowledge_search(
    ctx: RunContext[RunDeps],
    knowledge_base_id: str,
    query: Annotated[str, Field(min_length=1, max_length=MAX_SEARCH_QUERY_CHARS)],
    top_k: Annotated[int, Field(ge=1, le=20)] = 8,
    min_score: Annotated[float | None, Field(ge=0.0, le=1.0)] = None,
    filter: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The hidden `knowledge.search` tool (tool runs only): the retrieve search over one knowledge
    base of the run's tenant, with the tester's settings. Its embedding usage is recorded on the
    tool run (request key `embed:retrieve:{tool_call_id}`). Raises KnowledgeBaseNotFound when the
    knowledge base is not the tenant's (the run fails with that code)."""
    from eap_worker.runtime import get_runtime

    rt = get_runtime()
    tenant_id = ctx.deps.tenant_id
    run_id = str(ctx.deps.run_id)
    store = KnowledgeStore(rt.engine)
    live = await asyncio.to_thread(store.get_knowledge_bases, tenant_id, [knowledge_base_id])
    if not live:
        raise KnowledgeBaseNotFound(knowledge_base_id)
    kb = live[0]
    hits = await search_knowledge(
        settings=rt.settings, store=store, event_log=rt.event_log, tenant_id=tenant_id, run_id=run_id,
        tool_call_id=ctx.tool_call_id or "tool_run", query=query,
        targets=[SearchTarget(kb["id"], top_k, min_score, filter)], models={kb["id"]: kb["embedding_model"]},
    )
    text, sources = format_results(hits)
    log.info("knowledge.search run=%s hits=%d", run_id, len(hits))
    return {
        "knowledge_base_id": kb["id"],
        "embedding_model": kb["embedding_model"],
        "hits": [
            {
                **source_record(n, hit, run_numbered=False),
                "document_title": hit.document_title,
                "heading_path": list(hit.heading_path),
                "metadata": hit.metadata,
                "content": hit.content[:MAX_SEARCH_HIT_CONTENT_CHARS],
                "content_truncated": len(hit.content) > MAX_SEARCH_HIT_CONTENT_CHARS,
            }
            for n, hit in enumerate(hits, start=1)
        ],
        "text": text,  # exactly what `retrieve` would show the model for these hits
    }


# ------------------------------------------------------------------------------- secrets.request


def secrets_request_summary(args: dict[str, Any]) -> str:
    """The approval card's wording (D3): what the person is asked to store, and why."""
    return f"Store a secret named '{args.get('name')}' for: {args.get('purpose')}"


REPLACES_SECRET_SENTENCE = "This replaces the existing secret '{name}': what uses it gets the new value."


def secrets_request_card(engine: Any, tenant_id: str, args: dict[str, Any]) -> dict[str, Any] | None:
    """What the approval card of a `secrets.request` call adds to its waiting event (blocking: read it in the approval's
    begin step, which records it): `secret` `{name, exists}`, the fact the card is bound to (a secret that appears
    between the card and its approval makes the approval ask again), and, when the name is taken, the summary saying
    the approval replaces the existing secret. Names and facts only, never a value. None for a call that names no
    valid secret."""
    from eap_run_store.secrets import SecretStore
    from eap_schemas.secrets import is_secret_name

    name = args.get("name")
    if not isinstance(name, str) or not is_secret_name(name):
        return None
    exists = SecretStore(engine, None).meta(tenant_id, name) is not None
    card: dict[str, Any] = {"secret": {"name": name, "exists": exists}}
    if exists:
        base = secrets_request_summary(args).rstrip()
        base += "" if base.endswith((".", "!", "?")) else "."
        card["summary"] = f"{base} {REPLACES_SECRET_SENTENCE.format(name=name)}"
    return card


async def secrets_request(ctx: RunContext[RunDeps], name: str, purpose: str) -> dict[str, Any]:
    """Ask the person for a credential. The call is always gated: the person types the value into a
    masked card (Studio stores it, write-only) and approves; the tool then only checks that the secret
    exists and returns its reference `secret:<name>`. The value never reaches the model."""
    from eap_schemas.secrets import SECRET_REF_PREFIX, is_secret_name
    from eap_worker.runtime import get_runtime
    from eap_worker.secret_refs import secret_store
    from eap_secrets import SecretsError

    if not is_secret_name(name):
        return {"error": {"code": "secret_name_invalid", "message": "name must match ^[a-z][a-z0-9_.-]{0,63}$"}}
    try:
        store = secret_store(get_runtime().engine)
        stored = await asyncio.to_thread(store.resolve, ctx.deps.tenant_id, name) is not None
    except SecretsError:
        return {"error": {"code": "secret_unreadable", "message": "the secret store is not available"}}
    if not stored:
        return {"error": {"code": "secret_missing", "message": f"no secret named '{name}' was stored"}}
    return {"ref": f"{SECRET_REF_PREFIX}{name}", "stored": True}


def register_platform_tools(registry: ToolRegistry) -> None:
    """Register the hidden platform tools (tool runs only) in the worker's registry."""
    registry.register(KNOWLEDGE_SEARCH_DECLARATION, knowledge_search)
    from eap_worker.shared_memory import shared_memory_search

    registry.register(SHARED_MEMORY_SEARCH_DECLARATION, shared_memory_search)
    registry.register(TOOL_DECLARATIONS["secrets.request"], secrets_request, approval_summary=secrets_request_summary)
    from eap_worker.workflow_management import register_workflow_management_tools

    register_workflow_management_tools(registry)
    from eap_worker.operations_tools import register_operations_tools

    register_operations_tools(registry)
    from eap_worker.architect_tools import register_architect_tools

    register_architect_tools(registry)
    from eap_worker.platform_read_tools import register_platform_read_tools

    register_platform_read_tools(registry)
    from eap_worker.kb_source_tools import register_kb_source_tools

    register_kb_source_tools(registry)
    from eap_worker.http_tool import register_http_tool

    register_http_tool(registry)
    from eap_worker.feed_tool import register_feed_tool

    register_feed_tool(registry)
    from eap_worker.json_query_tool import register_json_query_tool

    register_json_query_tool(registry)
    from eap_worker.text_check_tool import register_text_check_tool

    register_text_check_tool(registry)
    from eap_worker.suggest_replies_tool import register_suggest_replies_tool

    register_suggest_replies_tool(registry)
    from eap_worker.html_extract_tool import register_html_extract_tool

    register_html_extract_tool(registry)
    from eap_worker.atproto_richtext_tool import register_atproto_richtext_tool

    register_atproto_richtext_tool(registry)
    from eap_worker.workflow_history_tool import register_workflow_history_tool

    register_workflow_history_tool(registry)
    from eap_worker.kb_originals_tool import register_kb_originals_tool

    register_kb_originals_tool(registry)


__all__ = [
    "HIDDEN_TOOL_IDS",
    "KB_GONE_ALL",
    "KB_GONE_ONE",
    "NO_RESULTS_TEXT",
    "RETRIEVE_INSTRUCTION",
    "RETRIEVAL_FAILED",
    "SOURCE_NUMBERING",
    "PlatformTool",
    "PlatformToolset",
    "RetrieveNumbering",
    "RetrieveTally",
    "RetrieveTool",
    "SearchTarget",
    "check_no_hidden_tools",
    "embedding_request_key",
    "format_results",
    "knowledge_search",
    "plan_searches",
    "platform_toolset_for_run",
    "register_platform_tools",
    "retrieve_definition",
    "retrieve_offset",
    "retrieve_tally",
    "search_knowledge",
    "source_count",
]
