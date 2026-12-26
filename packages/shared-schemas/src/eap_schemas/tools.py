"""Shared, execution-free declarations for platform tools."""

from __future__ import annotations

import json
import re
import warnings
from collections.abc import Iterable
from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from eap_schemas import settings as platform_settings
from eap_schemas.operations import MAX_WHY_CHARS, OPERATIONS_TOOL_ID
from eap_schemas.memory import DEFAULT_SHARED_RECALL_K, MAX_SHARED_RECALL_K
from eap_schemas.http_request import HTTP_REQUEST_SECRET_ARGS, HTTP_REQUEST_TOOL_ID, HTTP_REQUEST_UNSAFE_TOOL_ID
from eap_schemas.secrets import SecretArguments

_TOOL_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")


MAX_TOOL_SUMMARY_CHARS = 120
MAX_TOOL_INTEGRATION_CHARS = 40
# How Studio's tool pickers group the tools, and the order it shows them in.
# `unsafe` is for tools that reach past a platform safeguard: always last, and marked in pickers.
ToolCategory = Literal["general", "content", "knowledge", "integrations", "people", "workflow", "unsafe"]
TOOL_CATEGORIES: tuple[str, ...] = get_args(ToolCategory)
# Where a tool makes sense: an agent's tool list, a workflow tool step, or either.
ToolUsableIn = Literal["agent", "workflow", "both"]
# The end of a first sentence: `.!?` before a space (not after "e.g." or "i.e."), or a full-width one.
_SENTENCE_END = re.compile(r"(?<![ei]\.[ge]\.)(?<=[.!?])\s|(?<=[。！？])")


def tool_summary(description: str | None, summary: str | None = None) -> str:
    """The one-line human summary of a tool: the declared `summary`, else (an MCP tool) the first sentence of its
    description, cut at `MAX_TOOL_SUMMARY_CHARS`. Empty when there is neither."""
    if summary:
        return summary
    first_line = next((line.strip() for line in (description or "").splitlines() if line.strip()), "")
    sentence = " ".join(_SENTENCE_END.split(first_line, maxsplit=1)[0].split())
    if len(sentence) <= MAX_TOOL_SUMMARY_CHARS:
        return sentence
    cut = sentence[: MAX_TOOL_SUMMARY_CHARS - 1]
    # Back to the last whole word, unless that would throw away most of the line.
    if not sentence[len(cut)].isspace() and cut.rfind(" ") > MAX_TOOL_SUMMARY_CHARS // 2:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip() + "…"


def _without_titles(value: Any, *, properties_map: bool = False) -> Any:
    """Remove Pydantic's presentation-only titles from a JSON Schema tree."""
    if isinstance(value, dict):
        return {
            key: _without_titles(item, properties_map=key == "properties")
            for key, item in value.items()
            if properties_map or key != "title"
        }
    if isinstance(value, list):
        return [_without_titles(item) for item in value]
    return value


class ToolDeclaration(BaseModel):
    """Portable tool metadata and its validated input contract."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    # One line for people (Studio's tool lists). Never part of the prompt or of a spec: `description` is what the
    # model reads.
    summary: str | None = Field(default=None, max_length=MAX_TOOL_SUMMARY_CHARS)
    # Also for people only. Every declaration of this module states both (test_tool_metadata).
    category: ToolCategory | None = None
    usable_in: ToolUsableIn | None = None
    # Also for people only: the outside service a tool is for, when it serves just that one (Studio lists it under
    # "Integrations"). None: a general tool.
    integration: str | None = Field(default=None, min_length=1, max_length=MAX_TOOL_INTEGRATION_CHARS)
    side_effect: bool
    external_idempotent: bool
    input_model: type[BaseModel]
    # Where the arguments may refer to secrets (`secret:<name>`), and which of those a model may choose without
    # approval (eap_worker.guarded_call).
    secret_args: SecretArguments = SecretArguments()
    # Argument values that make a call of a side-effect tool safe to repeat ({argument: values}): such a call
    # is not recorded on the side-effect ledger.
    repeatable_when: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    # A side-effect tool whose every call may be made again after a crash (it finds what is already done): never
    # recorded on the side-effect ledger, so a step cut off midway runs again instead of failing unknown.
    safe_to_repeat: bool = False
    # The implementation reserves its own side-effect key for an agent run's call, so the guard adds no second.
    own_ledger: bool = False
    # One short example of the arguments, shown to the Architect next to the input schema.
    example: dict[str, Any] | None = None
    # What the tool returns: one example result and, where cheap, its JSON Schema. A step's output is exactly this
    # value (`steps.<id>.output`), so a workflow reads a field as `steps.<id>.output.<field>`.
    result_example: Any = None
    result_schema: dict[str, Any] | None = None

    @field_validator("integration")
    @classmethod
    def validate_integration(cls, value: str | None) -> str | None:
        """A service name is a heading: one line, no surrounding space."""
        if value is not None and (value != value.strip() or not value.isprintable()):
            raise ValueError("integration must be a single line with no leading or trailing space")
        return value

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        """Use the same provider-independent ID contract as AgentSpec."""
        if not _TOOL_ID_PATTERN.fullmatch(value):
            raise ValueError("tool id must match ^[a-z][a-z0-9_.-]{0,63}$")
        return value

    def input_json_schema(self) -> dict[str, Any]:
        """Return the tool input as provider-neutral JSON Schema."""
        schema = _without_titles(self.input_model.model_json_schema())
        schema.pop("description", None)
        return schema

    def matches_implementation_schema(self, implementation_schema: dict[str, Any]) -> bool:
        """True when a function's parameter schema is this declaration's input schema (presentation titles, which
        Pydantic AI keeps on nested models, do not count). Field constraints (minimum, maximum, etc.) are ignored
        because Pydantic AI's Tool class doesn't include them when deriving schemas."""
        decl_schema = self.input_json_schema()
        impl_schema = _without_titles(implementation_schema)
        return _without_constraints(decl_schema) == _without_constraints(impl_schema)


def _without_constraints(value: Any) -> Any:
    """Remove Field constraints (minimum, maximum, exclusiveMinimum, etc.) from a JSON Schema tree."""
    if isinstance(value, dict):
        return {
            key: _without_constraints(item)
            for key, item in value.items()
            if key not in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength", "minItems", "maxItems", "pattern", "const", "enum")
        }
    if isinstance(value, list):
        return [_without_constraints(item) for item in value]
    return value


class ClockNowInput(BaseModel):
    """Input for ``clock.now``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    offset_minutes: Annotated[int, Field(ge=-10080, le=10080, default=0)] = 0
    parts: bool = False


class ClockSleepInput(BaseModel):
    """Input for ``clock.sleep``: how long to wait, 1 to 120 whole seconds."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    seconds: Annotated[int, Field(ge=1, le=120)]


class TicketsCreateInput(BaseModel):
    """Input for ``tickets.create``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str
    body: str


class WorkflowsManageInput(BaseModel):
    """Input for ``workflows.manage``: none."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class OperationsProposeInput(BaseModel):
    """Input for ``operations.propose``: the operation, its arguments (the operation's own, from ``operations__find``) and
    why: the one thing the model writes on the card the person decides."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: str = Field(min_length=1, max_length=100)
    args: dict[str, Any]
    why: str = Field(max_length=MAX_WHY_CHARS)


class SecretsRequestInput(BaseModel):
    """Input for ``secrets.request``: the secret's name (the Secrets store's name pattern) and why."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    purpose: str


SUGGEST_REPLIES_TOOL_ID = "ui.suggest_replies"
MAX_SUGGESTED_REPLIES = 6
MAX_SUGGESTED_REPLY_CHARS = 120
SuggestedReplies = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=MAX_SUGGESTED_REPLY_CHARS)]],
    Field(min_length=1, max_length=MAX_SUGGESTED_REPLIES),
]


class UiSuggestRepliesInput(BaseModel):
    """Input for ``ui.suggest_replies``: the short replies Studio's chat shows as buttons. Plain text only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    replies: SuggestedReplies


HTTP_MAX_RESPONSE_BYTES_CAP = 262144
HTTP_MAX_REDUCED_RESPONSE_BYTES_CAP = 1_048_576
HTTP_BODY_SOURCE_DEFAULT_BYTES = 1_000_000
HTTP_BODY_SOURCE_MAX_BYTES = 5_000_000


class HttpBodySource(BaseModel):
    """``http.request``'s ``body_from_url``: the bytes to send are fetched first from an https image URL whose
    host is in ``allowed_hosts`` (at most ``max_bytes``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    max_bytes: int = Field(default=HTTP_BODY_SOURCE_DEFAULT_BYTES, ge=1, le=HTTP_BODY_SOURCE_MAX_BYTES)
    allowed_hosts: Annotated[list[Annotated[str, Field(min_length=1, max_length=253)]], Field(min_length=1, max_length=20)]


class HttpResponseQuery(BaseModel):
    """``http.request``'s ``response_query``: a JMESPath expression (as ``json.query``) over the JSON body."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    expression: Annotated[str, Field(max_length=500)]


class HttpExtractHtml(BaseModel):
    """``http.request``'s ``extract_html``: ``html.extract`` over the text body (``base_url`` defaults to the
    request URL)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["article", "links"]
    base_url: str | None = None
    max_graphemes: Annotated[int, Field(ge=1, le=20000)] = 4000
    root_selector: Annotated[str, Field(max_length=300)] | None = None
    include_patterns: list[str] | None = None
    exclude_patterns: list[str] | None = None
    allowed_hosts: Annotated[list[Annotated[str, Field(min_length=1, max_length=253)]], Field(max_length=20)] | None = None
    limit: Annotated[int, Field(ge=1, le=60)] = 20
    exclude_urls: Annotated[list[str], Field(max_length=200)] | None = None
    exclude_terms: Annotated[list[str], Field(max_length=50)] | None = None


class HttpParseFeed(BaseModel):
    """``http.request``'s ``parse_feed``: ``feed.parse`` over the text body (one document); ``label`` names its
    source."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_items: Annotated[int, Field(ge=1, le=50)] = 20
    max_age_hours: Annotated[float, Field(gt=0)] | None = None
    include_terms: Annotated[list[str], Field(max_length=200)] | None = None
    exclude_terms: Annotated[list[str], Field(max_length=200)] | None = None
    exclude_urls: Annotated[list[str], Field(max_length=200)] | None = None
    label: Annotated[str, Field(min_length=1, max_length=100)] | None = None


with warnings.catch_warnings():
    # The tool's argument is named `json` (what a caller writes); it shadows BaseModel.json, which
    # nothing here uses.
    warnings.simplefilter("ignore", UserWarning)

    class _HttpRequestBase(BaseModel):
        """What ``http.request`` and ``http.request_unsafe`` share: one request. `json` xor `body`
        (`body_conflict` otherwise; the tool checks it). Any string equal to ``secret:<name>`` (a header value may
        contain one) is the tenant's stored secret at send time."""

        model_config = ConfigDict(extra="forbid", frozen=True)

        method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
        headers: dict[str, str] | None = None
        query: dict[str, str] | None = None
        json: Any = None
        body: str | None = None
        timeout_s: int = Field(default=20, ge=1, le=30)
        max_response_bytes: int = Field(default=65536, ge=1, le=HTTP_MAX_REDUCED_RESPONSE_BYTES_CAP)
        drop_response_paths: list[Annotated[str, Field(pattern=r"^/")]] | None = Field(default=None, max_length=16)
        body_from_url: HttpBodySource | None = None
        response_query: HttpResponseQuery | None = None
        extract_html: HttpExtractHtml | None = None
        parse_feed: HttpParseFeed | None = None
        max_redirects: Annotated[int, Field(ge=0, le=5)] = Field(default=0)
        redirect_allowed_hosts: list[Annotated[str, Field(min_length=1, max_length=253)]] | None = Field(
            default=None, max_length=20)

        @model_validator(mode="after")
        def _cap_needs_a_reducer(self) -> "_HttpRequestBase":
            if self.max_response_bytes > HTTP_MAX_RESPONSE_BYTES_CAP and not (self.response_query or self.extract_html or self.parse_feed):
                raise ValueError("max_response_bytes above 262144 needs a reducer")
            return self

    class HttpRequestInput(_HttpRequestBase):
        """Input for ``http.request``: one HTTPS request, to `url` or through a `connection` set up under
        Settings → Connections (`path` below its base URL, or a `url` on one of its hosts). `https` only
        (`url_not_https`). The tool checks which of the three were given (`connection_target_invalid`)."""

        # Left out of a dump when unset, so a call without a connection is recorded as it was before them.
        url: str | None = Field(default=None, exclude_if=lambda v: v is None)
        connection: str | None = Field(default=None, exclude_if=lambda v: v is None)
        path: str | None = Field(default=None, exclude_if=lambda v: v is None)

    class HttpRequestUnsafeInput(_HttpRequestBase):
        """Input for ``http.request_unsafe``: `url` is required and there is no connection."""

        url: str


class WorkflowReturnInput(BaseModel):
    """Input for ``workflow.return``: any JSON value, and optionally how the run it ends is classed.

    ``outcome: "skipped"`` ends the run `skipped` (a "nothing to do" exit: outside a time slot, already
    posted, nothing new); the value is still the run's output. Absent, the run is `completed`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: Any
    outcome: Literal["completed", "skipped"] = "completed"


FEED_PARSE_TOOL_ID = "feed.parse"
FEED_TEXT_MAX_CHARS = 1048576


class FeedInput(BaseModel):
    """One feed of ``feed.parse``'s ``feeds``: its document, a label that becomes each item's ``source``, and an
    optional any-of term filter for this feed alone."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: Annotated[str, Field(max_length=FEED_TEXT_MAX_CHARS)]
    label: Annotated[str, Field(min_length=1, max_length=100)]
    include_terms: Annotated[list[str], Field(max_length=200)] | None = None


class FeedParseInput(BaseModel):
    """Input for ``feed.parse``: one RSS 2.0 or Atom document (`text`) or one to six labelled ones (`feeds`; exactly
    one of the two, `feed_args_invalid` otherwise) and the filters to apply. Pure: no I/O."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: Annotated[str, Field(max_length=FEED_TEXT_MAX_CHARS)] | None = None
    feeds: Annotated[list[FeedInput], Field(min_length=1, max_length=6)] | None = None
    max_items: Annotated[int, Field(ge=1, le=50)] = 20
    max_age_hours: Annotated[float, Field(gt=0)] | None = None
    include_terms: Annotated[list[str], Field(max_length=200)] | None = None
    exclude_urls: Annotated[list[str], Field(max_length=200)] | None = None
    exclude_terms: Annotated[list[str], Field(max_length=200)] | None = None
    now: str | None = None


JSON_QUERY_TOOL_ID = "json.query"
JSON_QUERY_DATA_MAX_BYTES = 1048576
JSON_QUERY_RESULT_MAX_BYTES = 262144


class JsonQueryInput(BaseModel):
    """Input for ``json.query``: any JSON value (at most 1 MiB serialised) and a JMESPath expression. Pure."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    data: Any
    expression: Annotated[str, Field(max_length=500)]

    @field_validator("data")
    @classmethod
    def _data_fits(cls, value: Any) -> Any:
        if len(json.dumps(value, ensure_ascii=False, default=str).encode()) > JSON_QUERY_DATA_MAX_BYTES:
            raise ValueError("data is larger than 1 MiB")
        return value


TEXT_CHECK_TOOL_ID = "text.check"


class VerbatimExempt(BaseModel):
    """What `max_verbatim_run` does not count as copying (summary side only); every part is off unless set."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    quoted: bool = False
    numbers: bool = False
    terms: Annotated[list[Annotated[str, Field(min_length=1, max_length=40)]], Field(max_length=100)] = []


class TextCheckRules(BaseModel):
    """The checks of ``text.check``; every one is off unless set."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    min_graphemes: Annotated[int, Field(ge=0, le=100000)] | None = None
    max_graphemes: Annotated[int, Field(ge=1, le=100000)] | None = None
    forbid_urls: bool = False
    forbid_hashtags: bool = False
    forbid_emoji: bool = False
    forbid_simplified_chinese: bool = False
    forbid_terms: Annotated[list[Annotated[str, Field(min_length=1, max_length=200)]], Field(max_length=200)] = []
    rumour_terms: Annotated[list[Annotated[str, Field(min_length=1, max_length=200)]], Field(max_length=200)] = []
    attribution_terms: Annotated[list[Annotated[str, Field(min_length=1, max_length=200)]], Field(max_length=200)] = []
    forbid_terms_ci: Annotated[list[Annotated[str, Field(min_length=1, max_length=200)]], Field(max_length=200)] = []
    min_han_ratio: Annotated[float, Field(ge=0, le=1)] | None = None
    max_verbatim_run: Annotated[int, Field(ge=1, le=100000)] | None = None
    verbatim_exempt: VerbatimExempt | None = None


class TextCheckInput(BaseModel):
    """Input for ``text.check``: a text, optionally the source it must not copy, and the rules. Pure."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: Annotated[str, Field(max_length=20000)]
    source: Annotated[str, Field(max_length=100000)] | None = None
    rules: TextCheckRules


ATPROTO_RICHTEXT_TOOL_ID = "atproto.richtext"
ATPROTO_RICHTEXT_MAX_TAGS = 8
ATPROTO_POST_MAX_GRAPHEMES = 300


class AtprotoRichtextDetect(BaseModel):
    """What ``atproto.richtext`` finds in the text; both default on."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tags: bool = True
    links: bool = True


class AtprotoRichtextInput(BaseModel):
    """Input for ``atproto.richtext``: a post text, optional tags to append, what to detect and the grapheme
    limit. Pure: no I/O."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: Annotated[str, Field(max_length=20000)]
    append_tags: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")]], Field(max_length=ATPROTO_RICHTEXT_MAX_TAGS)
    ] = []
    detect: AtprotoRichtextDetect = AtprotoRichtextDetect()
    max_graphemes: Annotated[int, Field(ge=1, le=3000)] = ATPROTO_POST_MAX_GRAPHEMES


HTML_EXTRACT_TOOL_ID = "html.extract"
HTML_EXTRACT_MAX_CHARS = 2 * 1024 * 1024
HTML_EXTRACT_MAX_LINKS = 60


class HtmlExtractInput(BaseModel):
    """Input for ``html.extract``: an HTML page (at most 2 MiB), the https URL it was fetched from (relative links
    are resolved against it) and a mode: ``article`` (one article's readable text and metadata) or ``links`` (the
    anchors of a listing page that match ``include_patterns``). Pure: no I/O. The size cap is the tool's own
    result (``html_too_large``), not a validation error."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    html: str
    base_url: str
    mode: Literal["article", "links"]
    max_graphemes: Annotated[int, Field(ge=1, le=20000)] = 4000
    root_selector: Annotated[str, Field(max_length=300)] | None = None
    include_patterns: list[str] | None = None  # at most 10 of 200 characters: the tool answers invalid_pattern
    exclude_patterns: list[str] | None = None
    allowed_hosts: Annotated[list[Annotated[str, Field(min_length=1, max_length=253)]], Field(max_length=20)] | None = None
    limit: Annotated[int, Field(ge=1, le=HTML_EXTRACT_MAX_LINKS)] = 20
    exclude_urls: Annotated[list[str], Field(max_length=200)] | None = None
    exclude_terms: Annotated[list[str], Field(max_length=50)] | None = None


class KbSourceGetInput(BaseModel):
    """Input for ``kb.source.get``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str


class SettingsConnectionCheckInput(BaseModel):
    """Input for ``settings.connection.check``; with `require_ok` a check that is not ok is returned as
    `{error: {code, message}}` (the check's error code), which fails a workflow tool step with that code."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    connection_id: str
    require_ok: bool = False


class KbSourceSyncInput(BaseModel):
    """Input for ``kb.source.sync``. `part_numbers` only in a targeted sync (at most 100, each 1..128 characters of
    ``[A-Za-z0-9._/-]``; the launch checks them and answers a stable code)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str
    mode: Literal["targeted", "incremental", "full"]
    part_numbers: list[str] = []
    restart: bool = False  # incremental / full: a new walk instead of resuming the stored cursor


KB_ORIGINALS_MOVE_TOOL_ID = "kb.originals.move"
# Tools only a workflow tool step may call: refused in an agent definition, when an agent run is built and as a
# tool test run. (`usable_in` alone is a label for pickers.)
WORKFLOW_STEP_ONLY_TOOL_IDS = frozenset({KB_ORIGINALS_MOVE_TOOL_ID})


def workflow_step_only_message(tool_id: str) -> str:
    return f"tool '{tool_id}' can only be called by a workflow tool step"


_Id = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")]


class KbOriginalsMoveInput(BaseModel):
    """Input for ``kb.originals.move``: the knowledge base (a literal in a workflow step: publishing checks the
    publisher's rights on it), optionally narrowed to one source's documents or to named ones, the most documents
    one call walks, and `after`, the previous call's `next_after`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    knowledge_base_id: _Id
    source_id: _Id | None = None
    document_ids: Annotated[list[_Id], Field(min_length=1, max_length=100)] | None = None
    max_documents: int = Field(default=100, ge=1, le=200)
    after: _Id | None = None


class WorkflowRunWaitInput(BaseModel):
    """Input for ``workflow.run.wait``: wait up to `wait_seconds` (1..300) for a run to end."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    wait_seconds: int = Field(default=30, ge=1, le=300)


class WorkflowRunResultInput(BaseModel):
    """Input for ``workflow.run.result``: the bounded report of a sync run; with `require_success` a failed,
    cancelled or attention-needing run is a stable error."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    require_success: bool = False


WORKFLOW_HISTORY_TOOL_ID = "workflow.history"
WORKFLOW_HISTORY_STATUSES = ("completed", "skipped", "failed")


class WorkflowHistoryInput(BaseModel):
    """Input for ``workflow.history``: what the calling workflow's own recent runs returned. `where` matches
    top-level fields of a run's output by equality; `select` is a dot path into the output; `distinct` defaults
    to true when `select` is set. Read-only; only a workflow tool step can call it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    since_hours: Annotated[int, Field(ge=1, le=168)] = 24
    where: dict[str, str | int | float | bool] | None = None
    select: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    statuses: Annotated[list[Literal["completed", "skipped", "failed"]], Field(min_length=1, max_length=3)] = ["completed"]  # noqa: RUF012 - pydantic copies the default
    limit: Annotated[int, Field(ge=1, le=500)] = 100
    distinct: bool | None = None


# What the two HTTP tools say alike: the result, and redirects, the body source and the reducers.
_HTTP_RESULT_TEXT = (
    'A non-2xx status is a result, not an error. Put a credential as secret:<name>; it is replaced at send time '
    'and never shown. A JSON answer is returned as json, anything else (RSS, HTML) as text. A transport failure '
    'is {error: {code}} (http_timeout, http_connect_failed, outbound_blocked, secret_not_found); for any method '
    'but GET it means nothing was sent. When such a request may have arrived and the answer is lost, there is no '
    'result: the run ends needs_attention. '
    'drop_response_paths removes JSON pointers from the answer before it is recorded. query is an object of '
    'strings. '
)
_HTTP_CONNECTION_TEXT = (
    'Give url, or connection (the name of a connection set up under Settings -> Connections, which adds its own '
    'credential) with path (below its base URL, starting with /) or with a url on one of its hosts. Do not set the '
    'header or query parameter the connection writes. '
)
_HTTP_OPTIONS_TEXT = (
    'REDIRECTS: redirects are not followed unless `max_redirects` is set; when > 0, each hop '
    '(301/302/303/307/308) is checked like a new request and must stay on the same host and port as the original '
    'URL or go to a host in `redirect_allowed_hosts` (host names, at most 20; another port counts as another '
    'host). Cross-host hops drop `Authorization` and `Cookie` headers and every header, query parameter and body '
    'that holds a secret; 303 and 301/302 on POST switch to GET without a body; 307/308 otherwise keep the '
    'method and body. The result gains `redirected_from` (the chain of URLs) only when at least one hop was '
    'followed. body_from_url {url, max_bytes (default 1000000, at most 5000000), allowed_hosts} sends bytes '
    'fetched from another https URL as the body (for a link-card thumbnail: the og_image of html.extract to '
    "com.atproto.repo.uploadBlob): that URL's host must be in allowed_hosts, it must answer an image/* type "
    'within max_bytes, else {error: {code: body_source_rejected, detail}}; Content-Type is the fetched one '
    "unless you set it; do not combine with json or body. REDUCERS: a workflow step's output is capped at 32 "
    'KiB, and a Bluesky feed or a web page is larger, so give at most one reducer and only its result is '
    'recorded (the raw body never is; max_response_bytes may then go up to 1048576, else 262144): response_query '
    '{expression} runs a JMESPath expression (as json.query) over the JSON body and returns it as json, e.g. a '
    'getAuthorFeed without reposts: {expression: "feed[?!reason].post.{uri: uri, text: record.text}"}; '
    'extract_html {mode article|links, base_url (default the request url), max_graphemes, root_selector, '
    'include_patterns, exclude_patterns, allowed_hosts, limit, exclude_urls, exclude_terms} runs html.extract '
    'over the text and returns it as text, e.g. {mode: "article", max_graphemes: 3000}; parse_feed {max_items, '
    'max_age_hours, include_terms, exclude_terms, exclude_urls, label} runs feed.parse over the text, e.g. '
    '{max_items: 10, exclude_urls: ["https://example.com/already-posted"]}. The result keeps status, ok, headers '
    "and elapsed_ms and adds reduced {kind, input_bytes}. A failed reduction is that tool's own {error: {code}} "
    'with request {status} alongside; two reducers are {error: {code: reducer_conflict}}. AT PROTOCOL: '
    'com.atproto.repo.putRecord replaces the whole record, so to change an existing one read it with '
    'com.atproto.repo.getRecord, keep every field of its value, change only what was asked and send swapRecord '
    'with the cid just read'
)


TOOL_DECLARATIONS: dict[str, ToolDeclaration] = {
    "clock.now": ToolDeclaration(
        id="clock.now",
        title="Current time",
        summary="Reads the current UTC time, optionally shifted or split into date and hour parts.",
        category="general",
        usable_in="both",
        description=(
            "Returns the current UTC time as an ISO string. offset_minutes (-10080..10080) shifts it; parts: true "
            "returns {iso, date, hour, minute, hour_prefix, weekday, epoch_s} instead, e.g. hour_prefix "
            "2026-11-20T06: to test whether a timestamp falls in the current clock hour"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=ClockNowInput,
        result_example="2026-11-18T09:30:00+00:00",
        result_schema={"oneOf": [
            {"type": "string", "format": "date-time"},
            {"type": "object", "properties": {
                "iso": {"type": "string", "format": "date-time"}, "date": {"type": "string"}, "hour": {"type": "string"},
                "minute": {"type": "string"}, "hour_prefix": {"type": "string"}, "weekday": {"type": "string"},
                "epoch_s": {"type": "integer"}}, "required": ["iso", "date", "hour", "minute", "hour_prefix", "weekday", "epoch_s"]},
        ]},
    ),
    "tickets.create": ToolDeclaration(
        id="tickets.create",
        title="Create ticket",
        summary="Creates a new ticket with a title and a body.",
        category="integrations",
        usable_in="both",
        description="Create a new ticket",
        side_effect=True,
        external_idempotent=True,
        own_ledger=True,
        input_model=TicketsCreateInput,
        result_example={"ticket_id": "T-123", "created": True},
        result_schema={"type": "object", "properties": {"ticket_id": {"type": "string"}, "created": {"type": "boolean"}}},
    ),
    "secrets.request": ToolDeclaration(
        id="secrets.request",
        title="Request a secret",
        summary="Asks a person to type a credential into a masked card; the agent only gets a reference.",
        category="people",
        usable_in="both",
        description=(
            "Ask the person for a credential. They type it into a masked card; you receive only a "
            "reference (secret:<name>) to pass as an argument, never the value"
        ),
        side_effect=True,
        external_idempotent=False,
        input_model=SecretsRequestInput,
        secret_args=SecretArguments(only=()),  # its arguments name a secret to store; none is resolved
        result_example={"ref": "secret:api-token", "stored": True},
        result_schema={"type": "object", "properties": {"ref": {"type": "string"}, "stored": {"type": "boolean"}}},
    ),
    "kb.source.get": ToolDeclaration(
        id="kb.source.get",
        title="Get a knowledge-base source",
        summary="Reads one knowledge-base source: its settings, last sync and progress.",
        category="knowledge",
        usable_in="both",
        description=(
            "Read one knowledge-base source of the tenant: its knowledge base, connection, kind, provider, "
            "name, enabled flag, non-secret config, last successful sync and a summary of its checkpoint"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=KbSourceGetInput,
        result_example={"id": "…", "knowledge_base_id": "…", "connection_id": "…", "kind": "…", "provider": "…", "name": "Docs", "enabled": True, "config": {}, "last_successful_sync_at": "2026-11-18T09:00:00+00:00", "last_checkpoint_summary": {"segments": 3, "has_cursor": False}, "last_source_revision": None, "created_at": "…", "updated_at": "…"},
    ),
    "settings.connection.check": ToolDeclaration(
        id="settings.connection.check",
        title="Check a connection",
        summary="Checks that a stored connection's credentials are accepted by the provider.",
        category="knowledge",
        usable_in="both",
        description=(
            "Check that a tenant connection works (its stored credentials are accepted by the provider). "
            "Returns ok, the time of the check and a stable error code; never a credential"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=SettingsConnectionCheckInput,
        result_example={"ok": True, "checked_at": "2026-11-18T09:30:00+00:00", "error_code": None},
        result_schema={"type": "object", "properties": {"ok": {"type": "boolean"}, "checked_at": {"type": "string"}, "error_code": {"type": ["string", "null"]}}},
    ),
    "kb.source.sync": ToolDeclaration(
        id="kb.source.sync",
        title="Start a knowledge-base source sync",
        summary="Starts a targeted, incremental or full sync of a knowledge-base source.",
        category="knowledge",
        usable_in="both",
        description=(
            "Start a targeted (with part_numbers), incremental or full synchronisation of a knowledge-base "
            "source. Returns the run id of the sync; use workflow.run.wait and workflow.run.result to follow it"
        ),
        side_effect=True,
        external_idempotent=True,
        own_ledger=True,
        input_model=KbSourceSyncInput,
        result_example={"run_id": "…", "status": "queued"},
        result_schema={"type": "object", "properties": {"run_id": {"type": "string"}, "status": {"type": "string"}}},
    ),
    KB_ORIGINALS_MOVE_TOOL_ID: ToolDeclaration(
        id=KB_ORIGINALS_MOVE_TOOL_ID,
        title="Move document originals to object storage",
        summary="Moves a batch of a knowledge base's document originals out of the database.",
        category="knowledge",
        usable_in="workflow",
        description=(
            "Move the originals of a knowledge base's documents from the database to the blob store, one bounded "
            "batch per call (usable only as a workflow tool step). knowledge_base_id is required and literal; "
            "source_id and document_ids narrow the documents; max_documents (1 to 200, default 100) bounds the "
            "call, which also starts no document after 120 seconds. after is the previous call's next_after: loop "
            "until next_after is null. Returns counts: moved, already_moved (in the blob store before this call), "
            "busy (an ingest is working on it: it moves on a later run), changed, failed, remaining (still in the "
            "database), bytes_freed and bytes_stored. Publishing a workflow with this step needs edit on the "
            "knowledge base and tenant admin. Errors: knowledge_base_not_found, source_not_found, "
            "blob_backend_not_set, original_unavailable (the store does not answer)"
        ),
        side_effect=True,
        external_idempotent=True,
        safe_to_repeat=True,
        input_model=KbOriginalsMoveInput,
        example={"knowledge_base_id": "00000000-0000-4000-8000-000000000000", "after": None},
        result_example={"moved": 100, "already_moved": 0, "busy": 0, "changed": 0, "failed": 0, "remaining": 250,
                        "bytes_freed": 140000000, "bytes_stored": 105000000,
                        "next_after": "00000000-0000-4000-8000-000000000001"},
        result_schema={
            "type": "object",
            "properties": {
                **{name: {"type": "integer"} for name in (
                    "moved", "already_moved", "busy", "changed", "failed", "remaining", "bytes_freed", "bytes_stored")},
                "next_after": {"type": ["string", "null"]},
            },
        },
    ),
    "workflow.run.wait": ToolDeclaration(
        id="workflow.run.wait",
        title="Wait for a run",
        summary="Waits up to five minutes for a run to end and reports its status.",
        category="workflow",
        usable_in="both",
        description=(
            "Wait up to wait_seconds (1 to 300) for a run of the tenant to end. Returns its status, when it "
            "last changed and whether it has ended"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=WorkflowRunWaitInput,
        result_example={"status": "completed", "updated_at": "2026-11-18T09:31:00+00:00", "terminal": True},
        result_schema={"type": "object", "properties": {"status": {"type": "string"}, "updated_at": {"type": ["string", "null"]}, "terminal": {"type": "boolean"}}},
    ),
    "workflow.run.result": ToolDeclaration(
        id="workflow.run.result",
        title="Get a sync run's report",
        summary="Reads the report of a source sync run: counts, progress and errors.",
        category="workflow",
        usable_in="both",
        description=(
            "The bounded report of a knowledge-base source sync run: counts, checkpoint and up to 50 errors. "
            "With require_success a failed, cancelled or attention-needing run is returned as an error"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=WorkflowRunResultInput,
        result_example={"run_id": "…", "status": "completed", "source_id": "…", "mode": "incremental", "discovered": 10, "inserted": 2, "updated": 1, "unchanged": 7, "documents_queued": 3, "failed": 0, "checkpoint": {}, "errors": []},
    ),
    "http.request": ToolDeclaration(
        id="http.request",
        title="HTTP request",
        summary="Sends one HTTPS request to an outside service and returns its answer.",
        category="general",
        usable_in="both",
        description=(
            'Send one HTTPS request (GET, POST, PUT, PATCH or DELETE) with optional headers, query and a JSON or text '
            'body, and return {status, ok, headers, json or text, elapsed_ms}. '
            + _HTTP_RESULT_TEXT
            + _HTTP_CONNECTION_TEXT
            + 'Private and metadata addresses are refused. '
            + _HTTP_OPTIONS_TEXT
        ),
        side_effect=True,
        external_idempotent=False,
        input_model=HttpRequestInput,
        secret_args=HTTP_REQUEST_SECRET_ARGS,
        repeatable_when={"method": ("GET",)},
        result_example={"status": 200, "ok": True, "headers": {"content-type": "application/json"}, "json": {"id": "abc"}, "elapsed_ms": 120},
        example={
            "method": "POST", "url": "https://api.example.com/v1/items",
            "headers": {"Authorization": "Bearer secret:api-token"}, "json": {"name": "x"},
            "drop_response_paths": ["/refreshToken"],
        },
    ),
    HTTP_REQUEST_UNSAFE_TOOL_ID: ToolDeclaration(
        id=HTTP_REQUEST_UNSAFE_TOOL_ID,
        title="HTTP request (unsafe, internal hosts)",
        summary="Sends one HTTP request to an internal host the operator listed; http is sent in plain text.",
        category="unsafe",
        usable_in="both",
        description=(
            'Send one HTTP or HTTPS request to an internal service the operator listed (for example a test ERP in the '
            'same cluster), with the arguments (no connection) and the result of http.request. UNSAFE: it may reach only the hosts '
            'listed in EAP_HTTP_UNSAFE_ALLOW_HOSTS, private addresses included, and over http everything sent, a '
            "secret:<name> credential too, travels in plain text. Use http.request for anything public. An agent's call "
            "always waits for a person's approval. Every URL (redirect hops and body_from_url included) may be http or "
            'https and must be on that list, else {error: {code: host_not_allowed}}. extract_html needs an https '
            'base_url, so set it on an http page. '
            + _HTTP_RESULT_TEXT
            + _HTTP_OPTIONS_TEXT
        ),
        side_effect=True,
        external_idempotent=False,
        input_model=HttpRequestUnsafeInput,
        secret_args=HTTP_REQUEST_SECRET_ARGS,
        repeatable_when={"method": ("GET",)},
        result_example={"status": 200, "ok": True, "headers": {"content-type": "application/json"}, "json": {"id": "abc"}, "elapsed_ms": 120},
        example={
            "method": "POST", "url": "http://erp.test.svc:8069/api/orders",
            "headers": {"Authorization": "Bearer secret:erp-key"}, "json": {"name": "x"},
        },
    ),
    "workflow.return": ToolDeclaration(
        id="workflow.return",
        title="Return a value",
        summary="Ends a workflow with a value, an error code or a skipped outcome.",
        category="workflow",
        usable_in="workflow",
        description=(
            "Return the given value unchanged. As a workflow's last step it shapes the run's output; with a value "
            "{error: {code, message}} it ends the run with that stable error code; with outcome \"skipped\" "
            "(default \"completed\") the run ends `skipped`, for a \"nothing to do\" exit"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=WorkflowReturnInput,
        secret_args=SecretArguments(only=()),  # the value is the run's output: nothing is resolved into it
        result_example={"ended": "nothing new"},
        example={"value": {"ended": "nothing new"}},
    ),
    "feed.parse": ToolDeclaration(
        id="feed.parse",
        title="Parse a feed",
        summary="Turns RSS or Atom documents into a filtered list of items, newest first.",
        category="content",
        usable_in="both",
        description=(
            "Parse RSS 2.0 or Atom into numbered items {id c1.., title, link, summary (plain text, at most 400 "
            "characters), published_at, source}, newest first, plus a one-line-per-item listing, the count and what "
            "was dropped. Give one document as text (up to 1 MiB) or one to six as feeds [{text, label, "
            "include_terms}], merged and numbered once; each item's source is its feed's label. Filters: max_items "
            "(1-50, default 20), max_age_hours, include_terms (an item needs one), exclude_urls, exclude_terms "
            "(all case-insensitive, over title and summary). Pure: it fetches nothing. An unreadable or "
            "unsupported document is the error feed_invalid; a bad choice of text and feeds is feed_args_invalid"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=FeedParseInput,
        result_example={"items": [{"id": "c1", "title": "…", "link": "https://example.com/a", "summary": "…", "published_at": "2026-11-18T08:00:00Z", "source": "Source A"}], "listing": "c1｜…｜…", "count": 1, "dropped": {"excluded_url": 0, "old": 0, "no_term": 0, "term": 0, "malformed": 0}},
        example={
            "feeds": [{"text": "<the text of an http.request GET>", "label": "Source A", "include_terms": ["keyword"]}],
            "max_age_hours": 24, "exclude_urls": ["https://example.com/already-posted"], "exclude_terms": ["term to skip"],
            "max_items": 10,
        },
    ),
    "json.query": ToolDeclaration(
        id="json.query",
        title="Query JSON",
        summary="Picks or reshapes parts of JSON data with a JMESPath expression.",
        category="general",
        usable_in="both",
        description=(
            "Run a JMESPath expression (at most 500 characters) over any JSON data (at most 1 MiB) and return "
            "{result}; a missing path is a null result. Projections, filters, pipes and multiselect hashes work: "
            "items[?id=='c3'] | [0], {links: feed[].uri}. Inside a filter or projection a name is the element's, not the "
            "data's: root() is the whole data, e.g. p[?!contains(root().seen, uri)]. Pure. Errors: expression_invalid, result_too_large "
            "(over 256 KiB)"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=JsonQueryInput,
        result_example={"result": {"id": "c2"}},
        result_schema={"type": "object", "properties": {"result": {}}, "required": ["result"]},
        example={"data": {"items": [{"id": "c1"}, {"id": "c2"}]}, "expression": "items[?id=='c2'] | [0]"},
    ),
    "workflow.history": ToolDeclaration(
        id="workflow.history",
        title="Recent runs of this workflow",
        summary="Reads what this workflow's recent runs returned, for example to skip repeats.",
        category="workflow",
        usable_in="workflow",
        description=(
            "Read what the calling workflow's own recent runs returned (any version, same tenant, never the calling "
            "run; dry runs included), newest first, as {items, count}. since_hours (1-168, default 24) is the window; "
            "statuses (completed, skipped, failed; default completed); where {field: value} keeps runs whose output "
            "has that top-level field equal to the value (string, number or boolean), e.g. {status: check_failed}; "
            "select is a dot path into the output (e.g. url) so each item is that value instead of the whole output "
            "(a run without it is left out); distinct (default true with select) drops repeated items; limit (1-500, "
            "default 100). To skip items your own recent runs rejected, read their urls here and add them to an "
            "exclude list. Read-only; usable only as a workflow tool step. The result is cut (truncated: true) to fit "
            "a step's output"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=WorkflowHistoryInput,
        result_example={"items": ["https://news.example.com/a/1", "https://news.example.com/a/2"], "count": 2},
        result_schema={
            "type": "object",
            "properties": {"items": {"type": "array", "items": {}}, "count": {"type": "integer"}, "truncated": {"type": "boolean"}},
            "required": ["items", "count"],
        },
        example={"since_hours": 24, "where": {"status": "check_failed"}, "select": "url"},
    ),
    "html.extract": ToolDeclaration(
        id="html.extract",
        title="Extract from HTML",
        summary="Extracts the article text or the matching links from an HTML page, without a browser.",
        category="content",
        usable_in="both",
        description=(
            "Read an HTML page (http.request's text, up to 2 MiB) without a browser. base_url is the https URL it came "
            "from. mode article returns {title, text, published_at, canonical_url, og_image, description, lang, "
            "graphemes}: text is the main readable content with navigation, ads, scripts and styles removed, cut at "
            "max_graphemes (default 4000); published_at is ISO or null; og_image is an absolute https URL or null "
            "(a link-card thumbnail for http.request body_from_url). mode links returns {items: [{id l1.., url, title, "
            "order}]}, where title is the link text, its title/aria-label, the image alt, or, for an image-only link, the "
            "headline of the enclosing card: the anchors (under root_selector, a CSS selector, if given) whose absolute URL matches one of "
            "include_patterns (RE2 regular expressions: at most 10 of 200 characters, no look-around or back-references; "
            "at least one) and none of exclude_patterns, de-duplicated "
            "(fragment, utm_* and fbclid dropped), the first limit (default 20, at most 60) in page order, and a "
            "dropped {scheme, host, duplicate, pattern, no_title, excluded_url, excluded_term} count. "
            "exclude_urls (links mode, at most 200, compared by the normalised URL) drops the links already handled, "
            "e.g. the post links from a getAuthorFeed, so limit counts only new links. "
            "exclude_terms (links mode, at most 50, case-insensitive) drops a link whose title contains one, "
            "e.g. 新聞稿 or 美通社 for press releases. Only https "
            "links are returned (javascript:, data: and http: are dropped), and a link to "
            "another host than base_url's is dropped unless the host is in allowed_hosts; og_image likewise needs "
            "its host to be base_url's or in allowed_hosts, else null. The output is plain text (all markup, "
            "scripts, styles and frames removed). Pure: it fetches nothing; a page of over 50,000 elements or 150 "
            "nesting levels is refused. Errors are results: {error: {code}} with html_too_large, html_unparseable, "
            "html_too_complex, no_patterns, invalid_pattern, selector_invalid, base_url_invalid"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=HtmlExtractInput,
        result_example={"title": "…", "text": "the article text", "published_at": "2026-11-18T08:00:00+00:00", "canonical_url": "https://news.example.com/a/1", "og_image": "https://news.example.com/a/1.jpg", "description": "…", "lang": "zh-Hant", "graphemes": 16},
        result_schema={"type": "object", "properties": {
            "title": {"type": "string"}, "text": {"type": "string"}, "published_at": {"type": ["string", "null"]},
            "canonical_url": {"type": ["string", "null"]}, "og_image": {"type": ["string", "null"]},
            "description": {"type": "string"}, "lang": {"type": ["string", "null"]}, "graphemes": {"type": "integer"},
            "items": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}, "url": {"type": "string"}, "title": {"type": "string"}, "order": {"type": "integer"}}}},
            "dropped": {"type": "object", "additionalProperties": {"type": "integer"}},
            "error": {"type": "object", "properties": {"code": {"type": "string"}}},
        }},
        example={
            "html": "<the text of an http.request GET>", "base_url": "https://news.example.com/section/politics",
            "mode": "links", "root_selector": "main", "include_patterns": ["^https://news\\.example\\.com/story/\\d+"],
            "exclude_patterns": ["/video/"], "limit": 10,
        },
    ),
    "text.check": ToolDeclaration(
        id="text.check",
        title="Check a text",
        summary="Cleans a draft and checks it for length, forbidden content and copying.",
        category="content",
        usable_in="both",
        description=(
            "Clean a text (trim, drop think-tags, a surrounding quote pair and a leading 摘要：) and run mechanical "
            "checks on it: grapheme length, no URLs, hashtags, emoji or Simplified Chinese, forbidden terms, a "
            "rumour term needs an attribution term, a minimum share of Han characters, and no long run copied from "
            "a source (verbatim fails when the longest shared run is >= max_verbatim_run, so 15 refuses a text that "
            "shares 15 characters in a row with the source and allows 14). Optional verbatim_exempt {quoted, numbers, terms} "
            "makes parts of the TEXT (never the source) act as breaks that end a run instead of counting: quoted = "
            "text inside 「」『』《》〈〉“” or \"\" (brackets included; a span of up to 40 graphemes, an unclosed quote "
            "or a longer span counts normally), numbers = digits (ASCII or full-width) with , . : / - and the units "
            "年 月 日 時 點 分 %, terms = up to 100 exact strings of 1 to 40 characters such as proper names. Text on "
            "both sides of a break never joins into one run. With it, and a source, the result also has "
            "verbatim_longest_run (the longest counted run) and, when verbatim fails, verbatim_run_text (the run, up "
            "to 60 characters, normalised). Returns {ok, text, reason, graphemes}; reason is the first failed check (empty, too_long, "
            "too_short, url, hashtag, emoji, simplified, forbidden_term, unattributed_rumour, not_chinese, "
            "verbatim) or null. Pure"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=TextCheckInput,
        result_example={"ok": True, "text": "the cleaned text", "reason": None, "graphemes": 16},
        result_schema={"type": "object", "properties": {"ok": {"type": "boolean"}, "text": {"type": "string"}, "reason": {"type": ["string", "null"]}, "graphemes": {"type": "integer"}}},
        example={
            "text": "the draft to check", "source": "the material it must not copy",
            "rules": {
                "min_graphemes": 20, "max_graphemes": 300, "forbid_urls": True, "forbid_hashtags": True,
                "forbid_emoji": True, "forbid_simplified_chinese": True, "forbid_terms": ["a banned word"],
                "rumour_terms": ["allegedly"], "attribution_terms": ["according to reports"],
                "min_han_ratio": 0.5, "max_verbatim_run": 15,
                "verbatim_exempt": {"quoted": True, "numbers": True, "terms": ["a proper name"]},
            },
        },
    ),
    "atproto.richtext": ToolDeclaration(
        id="atproto.richtext",
        title="Format Bluesky post: hashtags and links",
        summary="Formats rich text for a Bluesky post with working hashtags and links. Text only: it does not post.",
        category="integrations",
        integration="Bluesky",
        usable_in="both",
        description=(
            "Build the text and the facets of a Bluesky post. Hashtags and links are only real tags and links when "
            "the record carries app.bsky.richtext.facet entries with UTF-8 BYTE offsets (not character offsets, which "
            "are wrong for Chinese or emoji); this computes them. append_tags (up to 8 strings without #, 1 to 64 "
            "characters, no whitespace) are appended as a new line of '#Tag #Tag' unless the text already ends with "
            "exactly those tags. detect {tags, links} (both default true) finds #tags by Bluesky's own rules (a tag "
            "follows the start or whitespace, ends at whitespace or trailing punctuation, is not all digits, at most "
            "64 graphemes) and http(s) links (trailing punctuation dropped). Returns {text, facets, graphemes}: pass "
            "text as the record's text and facets as its facets; offsets index the final text, facets are sorted and "
            "never overlap. max_graphemes (default 300, the post limit): a longer final text is the error result "
            "{error: {code: text_too_long, graphemes, max_graphemes}}, never truncated; an append tag that would not "
            "be a tag (all digits) is {error: {code: invalid_tag}}. Pure"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=AtprotoRichtextInput,
        result_example={
            "text": "台北今天放晴\n#Taiwan #twsky",
            "facets": [
                {"index": {"byteStart": 19, "byteEnd": 26}, "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": "Taiwan"}]},
                {"index": {"byteStart": 27, "byteEnd": 33}, "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": "twsky"}]},
            ],
            "graphemes": 21,
        },
        result_schema={"type": "object", "properties": {
            "text": {"type": "string"}, "graphemes": {"type": "integer"},
            "facets": {"type": "array", "items": {"type": "object", "properties": {
                "index": {"type": "object", "properties": {"byteStart": {"type": "integer"}, "byteEnd": {"type": "integer"}}},
                "features": {"type": "array", "items": {"type": "object"}},
            }}},
            "error": {"type": "object", "properties": {"code": {"type": "string"}, "graphemes": {"type": "integer"}, "max_graphemes": {"type": "integer"}}},
        }},
        example={"text": "台北今天放晴，https://example.com", "append_tags": ["Taiwan", "twsky"], "detect": {"tags": True, "links": True}, "max_graphemes": 300},
    ),
    "clock.sleep": ToolDeclaration(
        id="clock.sleep",
        title="Sleep",
        summary="Waits 1 to 120 seconds, for pacing and demos.",
        category="workflow",
        usable_in="both",
        description=(
            "Waits 1 to 120 whole seconds, then returns {slept_seconds, finished_at} (UTC ISO). For pacing and demos "
            "(for example a durability demo), not for polling: use workflow.run.wait to wait for a run. For a longer "
            "wait, or until a time, use a workflow sleep step. Pure. The whole sleep happens inside one durable step, "
            "so a worker crash during it repeats only this step."
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=ClockSleepInput,
        example={"seconds": 15},
        result_example={"slept_seconds": 15, "finished_at": "2026-11-20T09:30:15+00:00"},
        result_schema={
            "type": "object",
            "properties": {"slept_seconds": {"type": "integer"}, "finished_at": {"type": "string", "format": "date-time"}},
            "required": ["slept_seconds", "finished_at"],
        },
    ),
    "workflows.manage": ToolDeclaration(
        id="workflows.manage",
        title="Manage workflows",
        summary="Lets the agent draft, publish, run and schedule workflows; publishing waits for a person.",
        category="workflow",
        usable_in="agent",
        description=(
            "Workflow management for an agent: this tool describes what a workflow may use and the agent's approval "
            "policy, and brings the workflows__* tools to draft, validate, publish and run workflows and to manage "
            "their schedules, as the person the run acts for. Publishing and activating wait for a person. A failed run "
            "says whose problem it is: report model, external service and platform failures; hand workflow definition "
            "problems to the Architect"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=WorkflowsManageInput,
        result_example={"approved": {"tools": [], "agents": []}, "policy": {"change_approval": "every_change"}},
    ),
    SUGGEST_REPLIES_TOOL_ID: ToolDeclaration(
        id=SUGGEST_REPLIES_TOOL_ID,
        title="Suggest replies",
        summary="Shows the person short replies as buttons under the answer in Studio's chat.",
        category="people",
        usable_in="agent",
        description=(
            "Show the person up to 6 buttons under your answer, in Studio's chat. Each reply is plain text of at most "
            "120 characters, written as the person's own next message and in their language; clicking a button sends "
            "exactly that text. Use it when you ask them to choose. It asks nothing and approves nothing: call it once, "
            "put the question in your answer, and end your turn"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=UiSuggestRepliesInput,
        example={"replies": ["Publish it", "Add an approval step first"]},
        result_example={"shown": 2},
        result_schema={"type": "object", "properties": {"shown": {"type": "integer"}}, "required": ["shown"]},
    ),
    OPERATIONS_TOOL_ID: ToolDeclaration(
        id=OPERATIONS_TOOL_ID,
        title="Propose operations",
        summary="Lets the agent propose a change to the platform as a card; a person decides, and nothing happens before.",
        category="workflow",
        usable_in="agent",
        description=(
            "Propose a change to the platform, such as publishing an agent's draft. You only propose: the platform writes "
            "a card from what it reads, shows it to a person with your reason, and nothing changes unless they approve it. "
            "Call operations__find to see which operations you may propose and their arguments, then operations__propose "
            "with operation (an id from operations__find, such as agent.publish), args (that operation's arguments) and "
            "why (one or two plain sentences, at most 500 characters, on why it should happen now). Never ask for a "
            "secret or a value through it"
        ),
        side_effect=False,
        external_idempotent=False,
        input_model=OperationsProposeInput,
        example={"operation": "agent.publish", "args": {"agent_id": "00000000-0000-0000-0000-000000000000"},
                 "why": "The new instructions are tested and ready."},
        result_example={"status": "succeeded", "code": None, "message": "version 2 is live", "ids": {"version": 2}},
    ),
}


# Platform tools (RAG and memory milestone). They are added to a run by the platform, never listed
# in `AgentSpec.tools`: `retrieve` when the spec attaches knowledge bases, `update_working_memory`
# when working memory is set and not read-only. No built-in or MCP tool may take these model-facing
# names. `view_knowledge_image` (images in knowledge bases) is offered next to `retrieve` to a model
# that takes images, and is reserved the same way. `final_result` (agent capabilities milestone) is the output tool of a spec with
# structured output (eap_schemas.output); it is reserved the same way. `knowledge.search` is the
# hidden tool behind the knowledge base search tester (tool runs only; excluded from the agent tool
# picker).
RETRIEVE_TOOL_NAME = "retrieve"
UPDATE_WORKING_MEMORY_TOOL_NAME = "update_working_memory"
OUTPUT_TOOL_NAME = "final_result"
VIEW_KNOWLEDGE_IMAGE_TOOL_NAME = "view_knowledge_image"
# Shared memory stores (docs/memory/shared-memory.md): offered to an agent that attaches stores (`memory.shared`); the
# two writing tools only when one of them is `read_write`.
RECALL_SHARED_MEMORY_TOOL_NAME = "recall_shared_memory"
REMEMBER_SHARED_MEMORY_TOOL_NAME = "remember_shared_memory"
FORGET_SHARED_MEMORY_TOOL_NAME = "forget_shared_memory"
SHARED_MEMORY_TOOL_NAMES: frozenset[str] = frozenset(
    {RECALL_SHARED_MEMORY_TOOL_NAME, REMEMBER_SHARED_MEMORY_TOOL_NAME, FORGET_SHARED_MEMORY_TOOL_NAME}
)
RESERVED_TOOL_NAMES: frozenset[str] = frozenset(
    {RETRIEVE_TOOL_NAME, UPDATE_WORKING_MEMORY_TOOL_NAME, OUTPUT_TOOL_NAME, VIEW_KNOWLEDGE_IMAGE_TOOL_NAME}
) | SHARED_MEMORY_TOOL_NAMES
KNOWLEDGE_SEARCH_TOOL_ID = "knowledge.search"
MAX_SEARCH_QUERY_CHARS = 2000


class KnowledgeSearchInput(BaseModel):
    """Input of the hidden ``knowledge.search`` tool (the knowledge base search tester, RM.11).

    The tenant always comes from the run, never from this input. `filter` follows the spec filter
    rules (`eap_schemas.knowledge.validate_filter`)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    knowledge_base_id: str
    query: str = Field(min_length=1, max_length=MAX_SEARCH_QUERY_CHARS)
    top_k: int = Field(default=8, ge=1, le=20)
    min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    filter: dict[str, Any] | None = None

    @field_validator("knowledge_base_id")
    @classmethod
    def _uuid(cls, value: str) -> str:
        import uuid

        try:
            return str(uuid.UUID(value))
        except ValueError:
            raise ValueError("knowledge_base_id must be a UUID") from None

    @field_validator("query")
    @classmethod
    def _query(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("query must not be blank")
        return value

    @field_validator("filter")
    @classmethod
    def _filter(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        from eap_schemas.knowledge import validate_filter

        checked = validate_filter(value)
        return None if checked is None else {k: list(v) if isinstance(v, tuple) else v for k, v in checked.items()}


# The hidden tool behind recall from outside an agent run (the recall API and `memory.recall` over MCP; tool runs only).
SHARED_MEMORY_SEARCH_TOOL_ID = "memory.search"


class SharedMemorySearchInput(BaseModel):
    """Input of the hidden ``memory.search`` tool. The tenant always comes from the run, never from this input; the
    store has checked the form of `subject`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    store_id: str
    query: str = Field(min_length=1, max_length=MAX_SEARCH_QUERY_CHARS)
    k: int = Field(default=DEFAULT_SHARED_RECALL_K, ge=1, le=MAX_SHARED_RECALL_K)
    subject: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("store_id")
    @classmethod
    def _uuid(cls, value: str) -> str:
        import uuid

        try:
            return str(uuid.UUID(value))
        except ValueError:
            raise ValueError("store_id must be a UUID") from None

    @field_validator("query")
    @classmethod
    def _query(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("query must not be blank")
        return value


# Hidden platform tools: registered in the worker for tool runs only, never in TOOL_DECLARATIONS
# (so never in the tool catalog, the agent tool picker or a workflow tool step), and refused in an
# agent spec's `tools` at publish and at run time.
KNOWLEDGE_SEARCH_DECLARATION = ToolDeclaration(
    id=KNOWLEDGE_SEARCH_TOOL_ID,
    title="Knowledge base search",
    summary="Searches one knowledge base, for the search tester.",
    category="knowledge",
    usable_in="both",
    description="Search one knowledge base of the tenant (the knowledge base search tester)",
    side_effect=False,
    external_idempotent=False,
    input_model=KnowledgeSearchInput,
)
SHARED_MEMORY_SEARCH_DECLARATION = ToolDeclaration(
    id=SHARED_MEMORY_SEARCH_TOOL_ID,
    title="Shared memory recall",
    summary="Recalls records of one shared memory store, for the recall API.",
    category="knowledge",
    usable_in="both",
    description="Recall records of one shared memory store of the tenant (the recall API and memory.recall over MCP)",
    side_effect=False,
    external_idempotent=False,
    input_model=SharedMemorySearchInput,
)
HIDDEN_TOOL_DECLARATIONS: dict[str, ToolDeclaration] = {
    KNOWLEDGE_SEARCH_TOOL_ID: KNOWLEDGE_SEARCH_DECLARATION,
    SHARED_MEMORY_SEARCH_TOOL_ID: SHARED_MEMORY_SEARCH_DECLARATION,
}


# `http.request_unsafe` exists only while the operator lists hosts for it. Every list, picker and publish check asks
# here; the worker's own reach is the same list (eap_worker.http_tool).
UNSAFE_HTTP_HOSTS_ENV = "EAP_HTTP_UNSAFE_ALLOW_HOSTS"
UNSAFE_TOOL_IDS: frozenset[str] = frozenset({HTTP_REQUEST_UNSAFE_TOOL_ID})


def unsafe_http_hosts() -> tuple[str, ...]:
    """The entries of EAP_HTTP_UNSAFE_ALLOW_HOSTS (`host` or `host:port`), empty by default."""
    raw = platform_settings.get(UNSAFE_HTTP_HOSTS_ENV) or ""
    return tuple(entry.strip() for entry in str(raw).split(",") if entry.strip())


def unavailable_tool_ids() -> frozenset[str]:
    """The declared tools this deployment does not have."""
    return frozenset() if unsafe_http_hosts() else UNSAFE_TOOL_IDS


def unavailable_tool_message(tool_id: str) -> str:
    return f"tool '{tool_id}' is not available on this platform: no host is listed in {UNSAFE_HTTP_HOSTS_ENV}"


def offered_tool_declarations() -> dict[str, ToolDeclaration]:
    """TOOL_DECLARATIONS without the tools this deployment does not have."""
    missing = unavailable_tool_ids()
    return {tool_id: d for tool_id, d in TOOL_DECLARATIONS.items() if tool_id not in missing}


# `secrets.request` (secret input milestone): asks the person for a credential through the approval card.
SECRETS_REQUEST_TOOL_ID = "secrets.request"

# The Architect's tools that change what is live or what runs by itself. A built-in agent that lists
# one must list it in `approvals.tools` too (defined here so the shared set below needs no import of
# `eap_schemas.architect`, which imports this package).
ARCHITECT_GATED_TOOL_IDS: tuple[str, ...] = (
    "architect.publish_agent",
    "architect.restore_agent_version",
    "architect.archive_agent",
    "architect.publish_workflow",
    "architect.restore_workflow_version",
    "architect.archive_workflow",
    "architect.set_workflow_schedule",
    "architect.create_eval_suite",
    "architect.add_eval_case",
    "architect.attach_scorer",
    "architect.start_eval_run",
    # The tenant's MCP servers: install a catalog entry, connect a remote by URL, enable, disable, start or stop one.
    "architect.install_mcp_server",
    "architect.connect_mcp_server",
    "architect.set_mcp_server_state",
)

# Tools that never run without a person's recorded approval: the API refuses a spec that lists one
# without an `approvals.tools` entry (422 approval_required) and the worker refuses the run.
ALWAYS_GATED_TOOL_IDS: frozenset[str] = frozenset({SECRETS_REQUEST_TOOL_ID}) | frozenset(ARCHITECT_GATED_TOOL_IDS)


def ungated_always_gated_tools(tools: Iterable[str], approvals_tools: Iterable[str] | None) -> list[str]:
    """The always-gated tools in `tools` that `approvals_tools` (spec.approvals.tools) does not list."""
    gated = set(approvals_tools or ())
    return [t for t in tools if t in ALWAYS_GATED_TOOL_IDS and t not in gated]


def builtin_tool_name(tool_id: str) -> str:
    """The model-facing name of a built-in tool id (dots become `__`)."""
    return tool_id.replace(".", "__")
