"""`link.resolve`: what a Studio link points to, for this tenant.

A person pastes `<studio>/datasets/<id>` (the route of a test suite before it became `/test-suites/<id>`) and asks what it
is. The answer must not depend on the asker knowing what Studio calls things: the route table (`eap_api.studio_links`, kept in step with Studio's route
helpers by a test) names the kind and the ids, and this tool looks the resource up with the service the HTTP route
calls, for the caller's tenant and a key's allowlists. A link into another tenant, or to something deleted, answers
`not_found` like an unknown id; text that is no Studio link answers `not_a_studio_link`. Nothing is created or changed.

Registered from `tools_evals.register_tools` (one module list in `server.build_server`, which this change leaves alone).
"""

from __future__ import annotations

import uuid
from typing import Any

from eap_schemas import settings as platform_settings

from eap_api import studio_links as links
from eap_api.mcp_control.helpers import not_found, require_agent, require_workflow, tenant_run
from eap_api.mcp_control.routing import McpToolError, call_service
from eap_api.mcp_control.server import current_ctx
from eap_api.services.masking import mask_value

NOT_A_STUDIO_LINK = "not_a_studio_link"
MEMORY_STORE_NOTE = (
    "shared memory stores are read by people and external agents, not looked up here; the kind and id are what the link says"
)


def _uuid_or_not_found(value: str, what: str) -> uuid.UUID:
    """A link's id as a UUID; an id that cannot be one is not any resource of this platform (404, not a bad argument)."""
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise not_found(what) from None


async def _agent_name(ctx: Any, agent_id: str) -> str:
    from eap_api.services.agents import AgentService

    require_agent(ctx, agent_id)
    aid = _uuid_or_not_found(agent_id, "Agent")
    agent, _revision = await call_service(ctx, AgentService, lambda s: s.get(ctx.tenant_id, aid))
    return agent["name"]


async def _workflow_name(ctx: Any, workflow_id: str) -> str:
    from eap_api.services.workflows import WorkflowService

    require_workflow(ctx, workflow_id)
    wid = str(_uuid_or_not_found(workflow_id, "Workflow"))
    workflow, _revision = await call_service(ctx, WorkflowService, lambda s: s.get(ctx.tenant_id, wid))
    return workflow["name"]


async def _best_effort(lookup: Any) -> str | None:
    """A name that decorates an answer (a run's agent): the answer stands without it."""
    try:
        return await lookup
    except McpToolError:
        return None


async def _suite(ctx: Any, suite_id: str) -> dict[str, Any]:
    from eap_api.mcp_control.tools_evals import _evals, _suite_target
    from eap_api.views import suite_json

    await _suite_target(ctx, suite_id)  # not_found for another tenant's suite or one of an agent the key may not use
    sid = _uuid_or_not_found(suite_id, "Suite")
    suite, _cases, target_name = await call_service(ctx, _evals(ctx), lambda s: s.get_suite(ctx.tenant_id, sid))
    shown = suite_json(suite, target_name)
    return {
        "name": shown["name"], "description": shown["description"], "target_kind": shown["target_kind"],
        "target_id": shown["target_id"], "target_name": target_name, "case_count": shown["case_count"],
        "archived": shown["archived"],
    }


async def resolve_resource(ctx: Any, ref: links.StudioRef) -> tuple[str | None, dict[str, Any]]:
    """`(name, extra fields)` of the tenant's resource the ref points to; McpToolError not_found when there is none."""
    kind = ref.kind
    if kind == links.AGENT:
        return await _agent_name(ctx, ref.id), {}
    if kind == links.AGENT_CONVERSATION:
        from eap_api.service_deps.agents import build_conversation_service

        agent_name = await _agent_name(ctx, ref.agent_id or "")
        cid = _uuid_or_not_found(ref.id, "Conversation")
        conv = await call_service(
            ctx, lambda db: build_conversation_service(db, ctx.stores[0], ctx.launcher), lambda s: s.get(ctx.tenant_id, cid),
        )
        if uuid.UUID(str(conv["agent_id"])) != uuid.UUID(ref.agent_id or ""):
            raise not_found("Conversation")  # the link names another agent than the conversation's
        # A title is the start of the first message unless somebody renamed the conversation.
        return mask_value(conv["title"]), {"agent_id": ref.agent_id, "agent_name": agent_name}
    if kind == links.WORKFLOW:
        return await _workflow_name(ctx, ref.id), {}
    if kind in (links.WORKFLOW_RUN, links.RUN, links.APPROVAL):
        run = await tenant_run(ctx, ref.id, kind="workflow" if kind == links.WORKFLOW_RUN else None)
        run_kind = run.get("kind") or "agent"
        extra: dict[str, Any] = {"run_kind": run_kind, "status": run.get("display_status") or run.get("status")}
        if kind == links.APPROVAL:
            extra["approval_key"] = ref.approval_key
        if run_kind == "workflow" and run.get("workflow_id"):
            extra["workflow_id"] = str(run["workflow_id"])
            name = await _best_effort(_workflow_name(ctx, str(run["workflow_id"])))
        else:
            extra["agent_id"] = str(run["agent_id"]) if run.get("agent_id") else None
            name = await _best_effort(_agent_name(ctx, str(run["agent_id"]))) if run.get("agent_id") else None
        if kind == links.WORKFLOW_RUN and ref.workflow_id and extra.get("workflow_id") not in (None, str(ref.workflow_id)):
            raise not_found("Run")  # the link names another workflow than the run's
        return name, extra
    if kind == links.TEST_SUITE:
        found = await _suite(ctx, ref.id)
        return found.pop("name"), found
    if kind == links.KNOWLEDGE_BASE:
        from eap_api.service_deps.knowledge import knowledge_service_of

        kb = await call_service(
            ctx, lambda _db: knowledge_service_of(ctx.app, ctx.launcher),
            lambda s: s.get_knowledge_base(ctx.tenant_id, str(_uuid_or_not_found(ref.id, "Knowledge base"))),
        )
        return kb.get("name"), {}
    if kind == links.MCP_SERVER:
        from eap_api.mcp_servers.managed import get_mcp_runtime
        from eap_api.service_deps.connections import build_mcp_server_service, get_outbound_policy

        sid = _uuid_or_not_found(ref.id, "MCP server")
        server = await call_service(
            ctx, lambda db: build_mcp_server_service(db, ctx.engine, get_outbound_policy(), get_mcp_runtime()),
            lambda s: s.get(ctx.tenant_id, sid),
        )
        return server.get("name"), {}
    if kind == links.MEMORY_STORE:
        return None, {"note": MEMORY_STORE_NOTE}
    raise McpToolError("internal", f"no lookup for {kind}")


def register_tools(tool: Any) -> None:
    @tool("link.resolve")
    async def link_resolve(url: str) -> dict[str, Any]:
        """What a Studio link points to: give a URL or a path (`<studio>/test-suites/<id>`, `/agents/<id>/chat/<id>`) and
        get {kind, id, name, studio_url, ...} for this tenant's resource: kind is agent, agent_conversation,
        workflow, workflow_run, run, test_suite (also called a dataset; the old /datasets/<id> links resolve too), knowledge_base,
        memory_store, mcp_server or approval. Answers not_a_studio_link when the text is no link to a resource
        page (or its host is not this platform's Studio) and not_found when the id is no resource of this tenant.
        Use it first whenever a person gives a link. Reads only."""
        ctx = current_ctx()
        studio = platform_settings.get("EAP_STUDIO_URL")
        parsed = links.parse(url, studio)
        if parsed.ref is None:
            raise McpToolError(NOT_A_STUDIO_LINK, f"not a link to a Studio resource: {parsed.reason}")
        ref = parsed.ref
        try:
            name, extra = await resolve_resource(ctx, ref)
        except McpToolError as exc:
            if exc.code == "not_found":
                raise McpToolError(
                    "not_found",
                    f"the link points to a {ref.kind.replace('_', ' ')} with id {ref.id}, and this tenant has none "
                    "with that id (it may belong to another tenant, be deleted, or this key may not see it)",
                ) from None
            raise
        ctx.audit.update(link_kind=ref.kind)
        result: dict[str, Any] = {
            "kind": ref.kind, "id": ref.id, "name": name,
            "studio_url": f"{(studio or '').rstrip('/')}{links.canonical_path(ref)}",
            "host_verified": parsed.host_checked,
        }
        result.update(extra)
        return result
