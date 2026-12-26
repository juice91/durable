"""Studio links: what a Studio URL or path points to (the `link.resolve` control tool's pure half).

ONE table, `BUILDERS`, names every route builder of Studio's route helpers (`apps/studio/src/lib/routes/*.ts`, the
only place Studio writes internal URLs) with the kind of resource its URL points to, or None for a page that holds
no resource id (a list, a settings tab, a catalog). `api_tests/test_studio_links.py` reads those TypeScript files as
text and fails when a builder is added, removed or renamed without a row here, or when a row's example path no
longer appears in its builder: a route change in Studio is then a reviewed change here too.

`parse` is a function of the string only (no I/O, no tenant): it names the kind and the ids; the tool looks the
resource up for the caller's tenant. An id in a URL proves nothing, so nothing here says a resource exists.

Old URLs keep resolving: `/test-suites/:id` and the former `/datasets/:id` are the same page (Studio names the list
"Test suites"; its route was `/datasets` until it moved and redirected), the retired `/traces/:id`, `/runs/:id` and `/playground?agent=` pages are recognised too.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping
from urllib.parse import parse_qsl, unquote, urlsplit

AGENT_TABS = ("chat", "traces", "editor", "memory", "tests", "access")
# `/workflows/<word>` pages that are not a workflow's id.
WORKFLOW_STATIC = ("schedules", "templates", "import")
MAX_URL_CHARS = 2000

# Kinds the resolver answers with.
AGENT = "agent"
AGENT_CONVERSATION = "agent_conversation"
WORKFLOW = "workflow"
WORKFLOW_RUN = "workflow_run"
RUN = "run"
TEST_SUITE = "test_suite"
KNOWLEDGE_BASE = "knowledge_base"
MEMORY_STORE = "memory_store"
MCP_SERVER = "mcp_server"
APPROVAL = "approval"
KINDS = (AGENT, AGENT_CONVERSATION, WORKFLOW, WORKFLOW_RUN, RUN, TEST_SUITE, KNOWLEDGE_BASE, MEMORY_STORE, MCP_SERVER, APPROVAL)


@dataclass(frozen=True)
class Builder:
    """One Studio route builder: the kind its URL points to (None: no resource id) and an example path
    (`{x}` marks an id) whose literal start must appear in the builder's TypeScript, so a moved route is caught."""

    kind: str | None
    example: str | None = None


# Every builder of `apps/studio/src/lib/routes/*.ts`, by name. `None` kinds say why in the comment.
BUILDERS: dict[str, Builder] = {
    # agents.ts
    "agents": Builder(None),  # the list
    "agentNew": Builder(None),  # a form
    "agentIndex": Builder(AGENT, "/agents/{id}"),
    "agentChat": Builder(AGENT_CONVERSATION, "/agents/{id}/chat/{conversation}"),
    "agentTraces": Builder(AGENT, "/agents/{id}/traces"),
    "agentEditor": Builder(AGENT, "/agents/{id}/editor"),
    "agentMemory": Builder(AGENT, "/agents/{id}/memory"),
    "agentTests": Builder(AGENT, "/agents/{id}/tests"),
    "agentAccess": Builder(AGENT, "/agents/{id}/access"),
    "agentTab": Builder(AGENT),  # composes the builders above
    "playground": Builder(AGENT_CONVERSATION, "/playground?agent={id}&conversation={conversation}"),  # retired URL
    "requestContext": Builder(None),  # a page of the agent's request context, no resource of its own
    # approvals.ts
    "approvals": Builder(None),  # the inbox
    "approval": Builder(APPROVAL, "/approvals?approval={run}:{key}"),
    # architect.ts
    "architect": Builder(None),
    "architectWorkflow": Builder(WORKFLOW, "/architect?workflow={id}"),
    # evaluation.ts
    "testSuites": Builder(None),  # the list
    "testSuite": Builder(TEST_SUITE, "/test-suites/{id}"),
    "scorers": Builder(None),
    "experiments": Builder(None),
    "workflowTests": Builder(WORKFLOW, "/workflows/{id}/tests"),
    # knowledge.ts
    "knowledge": Builder(None),
    "knowledgeBase": Builder(KNOWLEDGE_BASE, "/knowledge/{id}"),
    # mcp.ts
    "mcp": Builder(None),
    "mcpBrowse": Builder(None),
    "mcpServer": Builder(MCP_SERVER, "/mcp/{id}"),
    # memoryStores.ts
    "memoryStores": Builder(None),
    "memoryStore": Builder(MEMORY_STORE, "/memory/{id}"),
    # observability.ts
    "metrics": Builder(None),
    "traces": Builder(None),  # the list; one trace is `trace`
    "spans": Builder(None),
    "trace": Builder(RUN, "/traces?trace={id}"),
    "run": Builder(RUN),  # `trace` on its Events tab
    "threads": Builder(None),  # the list; a row opens the agent chat
    "logs": Builder(None),
    "legacyTracePath": Builder(RUN, "/traces/{id}"),
    "legacyRunPath": Builder(RUN, "/runs/{id}"),
    # processors.ts
    "processors": Builder(None),
    "processor": Builder(None),  # a processor type is a catalog name, not a tenant resource
    # settings.ts
    "settings": Builder(None),
    "settingsTab": Builder(None),
    "settingsProviders": Builder(None),
    "settingsApiKeys": Builder(None),
    "settingsOAuthClients": Builder(None),
    "connectApprove": Builder(None),  # a form; the short code is typed, never in the URL
    "settingsConnection": Builder(None),  # one connection by name on a settings tab; `link.resolve` has no connection kind
    "settingsApps": Builder(None),
    "settingsMembers": Builder(None),
    "settingsAudit": Builder(None),
    # tools.ts
    "tools": Builder(None),
    "tool": Builder(None),  # a tool is named by id, not a tenant resource
    # webhooks.ts, externalAccess.ts
    "webhooks": Builder(None),
    "externalAccess": Builder(None),
    # workflows.ts
    "workflows": Builder(None),
    "workflow": Builder(WORKFLOW, "/workflows/{id}"),
    "workflowSchedules": Builder(None),  # every schedule; Studio has no page for one schedule
    "workflowTemplates": Builder(None),
    "workflowImport": Builder(None),
    "workflowSchedule": Builder(WORKFLOW, "/workflows/{id}/schedules"),  # a schedule is the workflow's, no id in the URL
    "workflowTraces": Builder(WORKFLOW, "/workflows/{id}/traces"),
    "workflowRun": Builder(WORKFLOW_RUN, "/workflows/{id}/runs/{run}"),
}


@dataclass(frozen=True)
class StudioRef:
    """What a Studio path points to, before any lookup."""

    kind: str
    id: str
    agent_id: str | None = None  # of a conversation, or of a test suite reached through an agent's Tests tab
    workflow_id: str | None = None  # of a workflow run, or of a test suite reached through a workflow's Tests tab
    approval_key: str | None = None


def canonical_path(ref: StudioRef) -> str:
    """The Studio path of the resource (what Studio's route helpers build for it today)."""
    from urllib.parse import quote

    def q(value: str) -> str:
        return quote(value, safe="")

    if ref.kind == AGENT:
        return f"/agents/{q(ref.id)}"
    if ref.kind == AGENT_CONVERSATION:
        return f"/agents/{q(ref.agent_id or '')}/chat/{q(ref.id)}"
    if ref.kind == WORKFLOW:
        return f"/workflows/{q(ref.id)}"
    if ref.kind == WORKFLOW_RUN:
        return f"/workflows/{q(ref.workflow_id or '')}/runs/{q(ref.id)}"
    if ref.kind == RUN:
        return f"/traces?trace={q(ref.id)}"
    if ref.kind == TEST_SUITE:
        return f"/test-suites/{q(ref.id)}"
    if ref.kind == KNOWLEDGE_BASE:
        return f"/knowledge/{q(ref.id)}"
    if ref.kind == MEMORY_STORE:
        return f"/memory/{q(ref.id)}"
    if ref.kind == MCP_SERVER:
        return f"/mcp/{q(ref.id)}"
    if ref.kind == APPROVAL:
        return f"/approvals?approval={q(ref.id)}%3A{q(ref.approval_key or '')}"
    raise ValueError(f"no Studio path for kind {ref.kind}")


def parse_path(path: str, query: Mapping[str, str] | None = None) -> StudioRef | None:
    """The resource a Studio path (and its query) points to, or None for a page that holds none (a list, a tab
    of settings, a path Studio has no page for). Pure: the id may be anything; a lookup says whether it exists."""
    query = query or {}
    segs = [unquote(s) for s in path.split("/") if s]
    if not segs:
        return None
    head, rest = segs[0], segs[1:]

    if head == "agents" and rest:
        agent = rest[0]
        if agent == "new":
            return None
        tail = rest[1:]
        if not tail:
            return StudioRef(AGENT, agent)
        if tail[0] == "chat" and len(tail) == 2:
            return StudioRef(AGENT_CONVERSATION, tail[1], agent_id=agent)
        if tail[0] in AGENT_TABS and len(tail) == 1:
            if tail[0] == "tests" and query.get("suite"):
                return StudioRef(TEST_SUITE, query["suite"], agent_id=agent)
            return StudioRef(AGENT, agent)
        return None
    if head in ("datasets", "test-suites") and len(rest) == 1:
        return StudioRef(TEST_SUITE, rest[0])
    if head == "workflows" and rest:
        workflow = rest[0]
        tail = rest[1:]
        if not tail:
            return None if workflow in WORKFLOW_STATIC else StudioRef(WORKFLOW, workflow)
        if tail[0] == "runs" and len(tail) == 2:
            return StudioRef(WORKFLOW_RUN, tail[1], workflow_id=workflow)
        if tail[0] == "tests" and len(tail) == 1 and query.get("suite"):
            return StudioRef(TEST_SUITE, query["suite"], workflow_id=workflow)
        if tail[0] in ("schedules", "traces", "tests") and len(tail) == 1:
            return StudioRef(WORKFLOW, workflow)
        return None
    if head == "knowledge" and len(rest) == 1:
        return StudioRef(KNOWLEDGE_BASE, rest[0])
    if head == "memory" and len(rest) == 1:
        return StudioRef(MEMORY_STORE, rest[0])
    if head == "mcp" and len(rest) == 1:
        return None if rest[0] == "browse" else StudioRef(MCP_SERVER, rest[0])
    if head == "traces":
        if not rest and query.get("trace"):
            return StudioRef(RUN, query["trace"])
        if len(rest) == 1 and rest[0] != "spans":  # the retired /traces/:runId page
            return StudioRef(RUN, rest[0])
        return None
    if head == "runs" and len(rest) == 1:  # the retired /runs/:id page
        return StudioRef(RUN, rest[0])
    if head == "approvals" and not rest and query.get("approval"):
        run_id, _, key = query["approval"].partition(":")
        return StudioRef(APPROVAL, run_id, approval_key=key or None) if run_id and key else None
    if head == "architect" and not rest and query.get("workflow"):
        return StudioRef(WORKFLOW, query["workflow"])
    if head == "playground" and not rest and query.get("agent"):
        if query.get("conversation"):
            return StudioRef(AGENT_CONVERSATION, query["conversation"], agent_id=query["agent"])
        return StudioRef(AGENT, query["agent"])
    return None


@dataclass(frozen=True)
class Parsed:
    """A URL or path, split: `ref` (None: not a link to a resource), whether the host was checked, and why not."""

    ref: StudioRef | None
    host_checked: bool = False
    reason: str | None = None  # `not_a_studio_link` text


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url if "://" in url else f"//{url}")
    return (parts.hostname or "").lower(), str(parts.port or "")


def parse(text: str, studio_url: str | None = None) -> Parsed:
    """A pasted URL or path as a Studio ref. A bare path (`/test-suites/<id>`) is taken as Studio's. A URL is checked
    against `studio_url` (the host and port, and a base path Studio is served under) when that is set; when it is not,
    any host is accepted and `host_checked` is False."""
    raw = (text or "").strip().strip("<>\"'`")
    if not raw or len(raw) > MAX_URL_CHARS:
        return Parsed(None, reason="the value is empty or too long to be a Studio link")
    parts = urlsplit(raw)
    host_checked = False
    path = parts.path
    if "://" in raw or raw.startswith("//"):
        if parts.scheme not in ("http", "https", ""):
            return Parsed(None, reason="only http(s) links and Studio paths can be resolved")
        if studio_url:
            if _origin(raw) != _origin(studio_url):
                return Parsed(None, reason=f"the host {parts.netloc!r} is not this platform's Studio")
            host_checked = True
            base = urlsplit(studio_url).path.rstrip("/")
            if base:
                if path != base and not path.startswith(base + "/"):
                    return Parsed(None, reason="the path is outside the base path of this platform's Studio")
                path = path[len(base):]
    elif not raw.startswith("/"):
        return Parsed(None, reason="a Studio link is a URL or a path that starts with /")
    query = dict(parse_qsl(parts.query, keep_blank_values=False))
    ref = parse_path(path, query)
    if ref is None:
        return Parsed(None, host_checked, "the path is not a Studio page that points to one resource")
    return Parsed(ref, host_checked)


__all__ = [
    "BUILDERS", "Builder", "KINDS", "Parsed", "StudioRef", "canonical_path", "parse", "parse_path",
]
