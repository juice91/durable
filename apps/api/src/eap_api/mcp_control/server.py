"""The MCP control server: PydanticOS's functional namespace over Streamable HTTP at `/api/v1/mcp`.

One FastMCP server per process, stateless (every request is authenticated again; no state beyond the
transport). `McpControlASGI` authenticates each HTTP request from `Authorization: Bearer` (a tenant API
key, or the dev bearer in dev mode), then hands the request to FastMCP with the principal in the ASGI
scope. `register` wraps every tool and resource: it reads the principal, enforces the `manage` scope
on mutations (`may_call_change` holds the one exception, for the Architect's run of a connected chat product), takes a
per-key concurrency slot, writes the audit record and turns every refusal into `{error: {code, message}}` with MCP
isError. A tool body is validation plus one call into the shared
service (`eap_api.mcp_control.routing`).
"""

from __future__ import annotations

import functools
import json
import logging
from contextvars import ContextVar
from typing import Any, Callable

from fastmcp import FastMCP
from fastmcp.apps import AppConfig
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.exceptions import ResourceError
from fastmcp.server.dependencies import get_http_request
from fastmcp.tools.base import ToolResult
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from eap_api import control_catalog
from eap_api.audit import record_mcp_change
from eap_api.auth import bind_agui_actor
from eap_api.mcp_control.audit import audit_call
from eap_api.mcp_control.auth import (
    MCP_SCOPE,
    MISSING_MCP_SCOPE,
    PRINCIPAL_SCOPE_KEY,
    McpAuthError,
    actor_id,
    authenticate,
    has_manage,
    is_architect_only,
    is_architect_scoped_run,
    is_connection_without_manage,
)
from eap_api.mcp_control.instructions import ARCHITECT_INSTRUCTIONS
from eap_api.mcp_control.routing import Ctx, McpToolError
from eap_api.deps import mcp_limiter_of

log = logging.getLogger("eap_api.mcp_control")

DENIED_CODES = frozenset({"scope_required", "human_only", "forbidden"})
# The changing tools the Architect's run of an `architect` key may call, after its card (`may_call_change`). The guard
# checks nothing about the person behind the connection: a tool named here must check that person itself.
ARCHITECT_RUN_CHANGES = frozenset({"workflow.run.start", "workflow.schedule.set"})

MOUNT_PATH = "/api/v1/mcp"
# A result or resource is cut to this many bytes (the shared bound; tools bound their own lists further).
MAX_RESULT_BYTES = 256 * 1024
INSTRUCTIONS = (
    "PydanticOS control plane for one tenant. Tools are named by function: agent.*, workflow.*, kb.*, "
    "settings.*, mcp.*, approvals.*, webhook.*, memory.* (shared memory, read only). Read tools need any API key of the tenant; tools that change anything "
    "need a key with the `manage` scope. Errors are {error: {code, message}}. Secrets are never exposed."
)

_ctx: ContextVar[Ctx] = ContextVar("eap_mcp_ctx")


def current_ctx() -> Ctx:
    """The calling tenant's context, inside a tool or resource body."""
    return _ctx.get()


def _bound(data: Any) -> Any:
    """A result over MAX_RESULT_BYTES is replaced by a truncation notice (tools page their lists well below it)."""
    text = json.dumps(data, default=str)
    if len(text.encode("utf-8")) <= MAX_RESULT_BYTES:
        return data
    return {"truncated": True, "bytes": len(text.encode("utf-8")), "preview": text[:2000]}


def may_call_change(principal: Any, name: str) -> bool:
    """Who may call the tool `name` that changes things (`manage`). A principal with `manage`. And, for a tool in
    `ARCHITECT_RUN_CHANGES`, the Architect's own run of an `architect` key (a connected chat product's turn): the worker
    sends such a call only after a person approved its card, and the tool then checks the person behind the connection.
    The key itself may not call it. Every other changing tool is refused to that run and not listed for it
    (`ArchitectSurface`), so no card is raised that cannot succeed."""
    return has_manage(principal) or (name in ARCHITECT_RUN_CHANGES and is_architect_scoped_run(principal))


class _Guard:
    """The per-call envelope shared by tools and resources."""

    def __init__(self, name: str, manage: bool, human_only: bool = False, architect: bool = False) -> None:
        self.name, self.manage, self.human_only, self.architect = name, manage, human_only, architect

    async def enter(self) -> tuple[Ctx, Any, str]:
        request = get_http_request()
        principal = request.scope[PRINCIPAL_SCOPE_KEY]
        app = request.scope["eap.app"]
        ctx = Ctx(app=app, principal=principal)
        who = actor_id(principal)
        if self.human_only and principal.kind == "architect_run":
            # A tool that would let the Architect approve its own cards or drive itself.
            audit_call(principal=principal, tool=self.name, tenant_id=ctx.tenant_id, principal_id=who, outcome="denied", code="human_only")
            raise McpToolError("human_only", f"{self.name} is for a person or an external agent, not for the Architect")
        if principal.kind == "architect_run" and not (has_manage(principal) or MCP_SCOPE in principal.scopes):
            # A run a key started acts with the key's rights: a key that may not call this endpoint cannot through it.
            audit_call(principal=principal, tool=self.name, tenant_id=ctx.tenant_id, principal_id=who, outcome="denied", code="scope_required")
            raise McpToolError("scope_required", MISSING_MCP_SCOPE)
        # An OAuth grant's key may call exactly what is tagged `architect` (tools and resources), whatever its `manage`
        # flag says: the tag is the whole list. `register` derives it (every read, no change unless the tool asks).
        architect_only = is_architect_only(principal)
        if not self.architect and (architect_only or is_connection_without_manage(principal)):
            audit_call(principal=principal, tool=self.name, tenant_id=ctx.tenant_id, principal_id=who, outcome="denied", code="scope_required")
            raise McpToolError("scope_required", f"{self.name} is not available to a connected chat product")
        if self.manage and not architect_only and not may_call_change(principal, self.name):
            audit_call(principal=principal, tool=self.name, tenant_id=ctx.tenant_id, principal_id=who, outcome="denied", code="scope_required")
            raise McpToolError("scope_required", f"{self.name} needs an API key with the manage scope")
        lease = await mcp_limiter_of(app).acquire_async(f"{ctx.tenant_id}:{who}")
        if lease is None:
            audit_call(principal=principal, tool=self.name, tenant_id=ctx.tenant_id, principal_id=who, outcome="rate_limited", code="rate_limited")
            raise McpToolError("rate_limited", "too many concurrent calls for this key; retry shortly")
        return ctx, lease, who


def register(mcp: FastMCP) -> Callable[..., Callable[[Callable[..., Any]], Callable[..., Any]]]:
    """`tool(name, manage=False)` and `resource(uri)` decorators bound to `mcp`."""

    def tool(
        name: str, *, manage: bool = False, description: str | None = None, human_only: bool = False,
        internal: bool = False, architect: bool | None = None, app: AppConfig | None = None,
    ):
        """`human_only` keeps the tool away from the Architect's own `control__*` bridge (tag `human_only`).
        `internal` keeps it away from the Architect's model but lets the worker's own code call it as the
        Architect's run (tag `internal`): the bridge hides it from the model's toolset.

        `architect` says whether an OAuth grant's key may call it (tag `architect`, see `_Guard.enter`). Leave it out:
        a read tool is then allowed and a `manage` tool is not. True lets a changing tool through (only `agent.chat` and
        `approvals.decide`, which limit themselves to the grant's own conversations and runs); False withholds a read."""
        connected = not manage if architect is None else architect

        def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
            guard = _Guard(name, manage, human_only, connected)
            control_catalog.record(
                name, manage=manage, description=description or fn.__doc__, human_only=human_only, internal=internal
            )

            @functools.wraps(fn)
            async def wrapper(*args: Any, **kwargs: Any) -> ToolResult:
                lease = None
                try:
                    ctx, lease, who = await guard.enter()
                except McpToolError as exc:
                    return ToolResult(structured_content=exc.body, is_error=True)
                token = _ctx.set(ctx)
                bind_agui_actor(ctx.principal)  # a run this tool starts names who started it
                try:
                    if manage and ctx.principal.kind == "architect_run" and not is_architect_scoped_run(ctx.principal):
                        # Design 8: the Architect acts with the requesting user's rights and never more. A viewer's
                        # Architect turn gets the read tools only; the services check each resource for the same user.
                        # The run of an `architect` key without `manage` is not covered: it names no tenant writer to
                        # check, only the person behind the connection, and the one kind of tool it reaches here
                        # (`ARCHITECT_RUN_CHANGES`) checks that person itself.
                        if not await run_in_threadpool(ctx.access.allowed, "write", "tenant", None):
                            raise McpToolError("forbidden", f"{name} changes things, and the person this turn acts for may only read")
                    data = await fn(*args, **kwargs)
                    audit_call(principal=ctx.principal, tool=name, tenant_id=ctx.tenant_id, principal_id=who, outcome="ok", detail=ctx.audit)
                    if manage:
                        await record_mcp_change(ctx, name, "success")
                    return ToolResult(structured_content=_bound(data))
                except McpToolError as exc:
                    audit_call(principal=ctx.principal, tool=name, tenant_id=ctx.tenant_id, principal_id=who, outcome="error", code=exc.code,
                               detail=ctx.audit)
                    if manage:
                        await record_mcp_change(ctx, name, "denied" if exc.code in DENIED_CODES else "failed")
                    return ToolResult(structured_content=exc.body, is_error=True)
                except Exception:  # noqa: BLE001 - never a traceback to the client
                    log.exception("mcp tool %s failed", name)
                    audit_call(principal=ctx.principal, tool=name, tenant_id=ctx.tenant_id, principal_id=who, outcome="error", code="internal")
                    if manage:
                        await record_mcp_change(ctx, name, "failed")
                    return ToolResult(
                        structured_content={"error": {"code": "internal", "message": "the call failed; see the platform logs"}},
                        is_error=True,
                    )
                finally:
                    _ctx.reset(token)
                    lease.release()

            mcp.tool(name=name, description=description or (fn.__doc__ or "").strip() or None, output_schema=None,
                     tags=({"manage"} if manage else {"read"}) | ({"human_only"} if human_only else set())
                     | ({"internal"} if internal else set()) | ({"architect"} if connected else set()), app=app)(wrapper)
            return wrapper

        return decorate

    def resource(uri: str, *, architect: bool = True):  # resources only read, so a connected chat product gets them
        def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
            guard = _Guard(uri, False, architect=architect)

            @functools.wraps(fn)
            async def wrapper(*args: Any, **kwargs: Any) -> str:
                try:
                    ctx, lease, who = await guard.enter()
                except McpToolError as exc:
                    raise ResourceError(json.dumps(exc.body)) from None
                token = _ctx.set(ctx)
                try:
                    data = await fn(*args, **kwargs)
                    audit_call(principal=ctx.principal, tool="resource:" + uri.split("{")[0], tenant_id=ctx.tenant_id, principal_id=who, outcome="ok")
                    return json.dumps(_bound(data), default=str)
                except McpToolError as exc:
                    audit_call(principal=ctx.principal, tool="resource:" + uri.split("{")[0], tenant_id=ctx.tenant_id, principal_id=who,
                               outcome="error", code=exc.code)
                    raise ResourceError(json.dumps(exc.body)) from None
                finally:
                    _ctx.reset(token)
                    lease.release()

            mcp.resource(uri, mime_type="application/json", tags={"architect"} if architect else None)(wrapper)
            return wrapper

        return decorate

    return tool, resource  # type: ignore[return-value]


def _challenge() -> str:
    """The 401 challenge. While MCP OAuth is on it points a client at the protected-resource document (RFC 9728), which is
    how a chat product finds the authorization server; off, it is the bare `Bearer` it always was."""
    from eap_api.mcp_oauth_settings import McpOAuthSettings

    settings = McpOAuthSettings.from_env()
    if not settings.enabled:
        return "Bearer"
    return f'Bearer resource_metadata="{settings.protected_resource_metadata_url}", scope="architect"'


def _principal_of_request() -> Any:
    try:
        return get_http_request().scope.get(PRINCIPAL_SCOPE_KEY)
    except RuntimeError:  # no HTTP request (an in-process call)
        return None


class ArchitectSurface(Middleware):
    """What an architect-only key sees: the tools and resources tagged `architect` (the reads, plus the two ways it may
    cause a change), and the role statement as the `initialize` instructions. The Architect's run of a key without
    `manage` is listed no changing tool it may not call (`may_call_change`). Everyone else sees the endpoint as it was.
    The guard enforces the same lists on every call."""

    @staticmethod
    def _only(principal: Any) -> bool:
        return principal is not None and is_architect_only(principal)

    async def on_list_tools(self, context: MiddlewareContext, call_next: Any) -> Any:
        tools = await call_next(context)
        principal = _principal_of_request()
        if principal is not None and principal.kind == "architect_run":
            return [
                t for t in tools
                if "manage" not in (t.tags or ()) or may_call_change(principal, t.name)
            ]
        return [t for t in tools if "architect" in (t.tags or ())] if self._only(principal) else tools

    async def on_list_resources(self, context: MiddlewareContext, call_next: Any) -> Any:
        found = await call_next(context)
        return [r for r in found if "architect" in (r.tags or ())] if self._only(_principal_of_request()) else found

    async def on_list_resource_templates(self, context: MiddlewareContext, call_next: Any) -> Any:
        found = await call_next(context)
        return [r for r in found if "architect" in (r.tags or ())] if self._only(_principal_of_request()) else found

    async def on_initialize(self, context: MiddlewareContext, call_next: Any) -> Any:
        result = await call_next(context)
        if result is not None and self._only(_principal_of_request()):
            return result.model_copy(update={"instructions": ARCHITECT_INSTRUCTIONS})
        return result


class McpControlASGI:
    """Authenticates a request, puts the principal in the scope and hands it to the FastMCP app."""

    def __init__(self, app: Any, inner: Any) -> None:
        self.app, self.inner = app, inner

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        try:
            client = scope.get("client")
            principal = await authenticate(
                self.app,
                headers.get("authorization"),
                headers.get("origin"),
                headers=headers,
                peer_host=client[0] if client else None,
            )
        except McpAuthError as exc:
            code = "unauthorized" if exc.status == 401 else "forbidden"
            response = JSONResponse(
                {"error": {"code": code, "message": exc.message}},
                status_code=exc.status,
                headers={"WWW-Authenticate": _challenge()} if exc.status == 401 else None,
            )
            await response(scope, receive, send)
            return
        scope = {**scope, PRINCIPAL_SCOPE_KEY: principal, "eap.app": self.app}
        await self.inner(scope, receive, send)


def build_server() -> FastMCP:
    from eap_api.mcp_control import (
        approval_card, resources, tools_evals, tools_manage, tools_read, tools_run_subscriptions, tools_runs, tools_webhooks,
    )

    mcp = FastMCP("PydanticOS", instructions=INSTRUCTIONS, middleware=[ArchitectSurface()])
    tool, resource = register(mcp)
    tools_read.register_tools(tool)
    tools_runs.register_tools(tool)
    tools_manage.register_tools(tool)
    tools_evals.register_tools(tool)
    tools_webhooks.register_tools(tool)
    tools_run_subscriptions.register_tools(tool)
    resources.register_resources(resource)
    approval_card.register(mcp, tool)
    return mcp


def mount_mcp_control(app: Any) -> Any:
    """Serve the control endpoint at POST /api/v1/mcp (and the transport's GET/DELETE) on `app`."""
    mcp = build_server()
    inner = mcp.http_app(path=MOUNT_PATH, stateless_http=True)
    handler = McpControlASGI(app, inner)
    app.router.routes.append(Route(MOUNT_PATH, handler))
    return inner
