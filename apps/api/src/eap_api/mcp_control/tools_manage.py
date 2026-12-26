"""Mutation tools: they need an API key with the `manage` scope (the dev bearer has it in dev mode).

Each body validates its arguments with the platform's own request models, then calls the service the
HTTP route calls (publish, restore and archive, source syncs, runs through the launcher, approval
decisions). So a refusal here is exactly the refusal Studio gets. Nothing here stores or reads a secret: connection credentials are `secret:<name>` references,
managed-server variables the catalog marks secret must be references too, and no tool writes
`/secrets`.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from eap_iam import acting_key

from eap_api.mcp_control.helpers import (
    MAX_WAIT_SECONDS, approvals, clip, guard_json, not_found, pending_approval, refuse_masked, require_agent, require_unrestricted, require_workflow,
    run_service, schedules, tenant_run, uid, wait_for_run, with_approval_link, workflow_runs,
)
from eap_api.mcp_control.auth import is_architect_only, is_architect_scoped_run, oauth_ids
from eap_api.mcp_control.routing import McpToolError, call_service, call_with_revision, revision_reader, translate
from eap_api.mcp_control.server import current_ctx
from eap_api.ports import TERMINAL_RUN_STATUSES
from eap_api.services.masking import mask_value

CHAT_DEFAULT_WAIT_SECONDS = 120
REEXTRACT_DOCUMENT_LIMIT = 100  # documents named in a kb.reextract result (the counts cover all of them)
MAX_CHAT_MESSAGE_BYTES = 32 * 1024


def _model(cls: Any, **fields: Any) -> Any:
    try:
        return cls(**fields)
    except Exception as exc:  # noqa: BLE001 - pydantic ValidationError; translate() re-raises anything else
        raise translate(exc) from None


async def _with_publish_refusals(ctx: Any, agent: dict[str, Any]) -> dict[str, Any]:
    """The saved agent, with `warnings` when publishing its draft would be refused or it names a secret badly."""
    from eap_api.services.agents import AgentService

    warnings = await call_service(ctx, AgentService, lambda s: s.draft_refusals(ctx.tenant_id, agent["id"]))
    warnings += [w["message"] for w in agent.get("warnings", ())]
    return {**agent, "warnings": warnings} if warnings else agent


async def require_connection_person(ctx: Any, workflow_id: str) -> None:
    """The person behind the connection whose Architect run starts or schedules `workflow_id` is still allowed to run
    it (refused as `forbidden`, or `not_found` for a workflow they may not see)."""
    from eap_api.service_deps.architect_run_start import build_architect_run_start_service

    wid = str(uid(workflow_id, "workflow_id"))
    key_id = None if ctx.principal.iam is None else acting_key(ctx.principal.iam)
    await call_service(
        ctx, lambda _db: build_architect_run_start_service(ctx.app),
        lambda s: s.require_person(ctx.tenant_id, str(key_id), ctx.principal.scopes, wid))


def register_tools(tool: Any) -> None:
    # ------------------------------------------------------------------------------- provenance

    @tool("provenance.record", manage=True, internal=True)
    async def provenance_record(
        kind: Literal["agent", "workflow"], definition_id: str, card: Literal["draft", "publish"] = "draft",
        version: int | None = None,
    ) -> dict[str, Any]:
        """Record what the Architect's run based a draft (or a publish card with its `version`) on. Only the
        Architect's own run may call it, and the platform's code does so, not the model: the hashes, principal
        and tool-call names come from the run's own recorded events."""
        from eap_api.mcp_servers.managed import get_mcp_runtime
        from eap_api.service_deps.connections import get_outbound_policy
        from eap_api.service_deps.system_context import build_provenance_service
        from eap_api.services.capabilities import Viewer

        ctx = current_ctx()
        viewer = Viewer(ctx.tenant_id, ctx.principal.kind, ctx.principal.user_id or ctx.principal.key_id)
        return await call_service(
            ctx, lambda db: build_provenance_service(db, ctx.engine, get_outbound_policy(), get_mcp_runtime()),
            lambda s: s.record(viewer, kind=kind, definition_id=definition_id, card=card, version=version))

    # ------------------------------------------------------------------------------- workflow import

    @tool("workflow.import", manage=True)
    async def workflow_import(
        content: str, attest: bool, format: Literal["n8n", "dify"] | None = None, file_name: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Create drafts (agents and workflows) from an n8n workflow or Dify app file, with a conversion report.
        `content` is the file's text; `attest` must be true: the person says they may use the file. Nothing is
        published, scheduled or triggered. Preview first with workflow.import.preview."""
        from eap_api.workflows.import_schemas import CreateImportRequest
        from eap_api.service_deps.workflow_imports import build_workflow_import_service

        ctx = current_ctx()
        require_unrestricted(ctx, "import workflows")
        body = _model(CreateImportRequest, content=content, attest=attest, format=format, file_name=file_name,
                      source=source)
        return await call_service(
            ctx, lambda db: build_workflow_import_service(ctx.engine, run_service(ctx)(db)),
            lambda s: s.create(ctx.tenant_id, ctx.actor.user_id, body.content, body.format, body.file_name,
                               body.source))

    @tool("workflow.import.resolve", manage=True, human_only=True)
    async def workflow_import_resolve(workflow_id: str, complete: bool = False) -> dict[str, Any]:
        """Ask the tenant's Architect to resolve the open items of an imported workflow. It saves a new draft and never
        publishes; with `complete` it may install a catalog MCP server, each install behind a person's approval. Read
        the outcomes with workflow.import.resolution once the run (`resolution.run_id`) has ended."""
        from eap_api.service_deps.import_resolution import build_import_resolution_service

        ctx = current_ctx()
        require_unrestricted(ctx, "ask the Architect about an import")
        require_workflow(ctx, workflow_id)
        return await call_service(
            ctx, lambda db: build_import_resolution_service(db, ctx.engine, run_service(ctx)(db)),
            lambda s: s.start(ctx.tenant_id, workflow_id, complete=complete))

    # ------------------------------------------------------------------------------- agents

    @tool("agent.save_draft", manage=True)
    async def agent_save_draft(spec: dict[str, Any], agent_id: str | None = None) -> dict[str, Any]:
        """Create an agent from `spec` (an AgentSpec), or replace the draft of `agent_id`. Returns the agent, with
        `warnings` when publishing the draft would be refused: fix those before you publish. Publishing is a separate
        step (agent.publish)."""
        from eap_api.schemas import AgentCreate, AgentUpdate
        from eap_api.services.agents import AgentService

        ctx = current_ctx()
        guard_json(spec, "spec")
        if agent_id is None:
            require_unrestricted(ctx, "create agents")
            body = _model(AgentCreate, spec=spec)
            agent, _revision = await call_service(ctx, AgentService, lambda s: s.create(ctx.tenant_id, body.spec))
            return await _with_publish_refusals(ctx, agent)
        require_agent(ctx, agent_id)
        body = _model(AgentUpdate, spec=spec)
        aid = uid(agent_id, "agent_id")
        async def patch(pre: Any) -> dict[str, Any]:
            agent, _revision = await call_service(
                ctx, AgentService, lambda s: s.patch(ctx.tenant_id, aid, body.spec, pre.expected))
            return agent

        saved = await call_with_revision(
            ctx, revision_reader(ctx, "agents", str(aid)), patch, "agent")
        return await _with_publish_refusals(ctx, saved)

    @tool("agent.publish", manage=True)
    async def agent_publish(agent_id: str, approved_draft_hash: str | None = None) -> dict[str, Any]:
        """Publish the agent's draft as the next immutable version, with the same checks as Studio. Returns
        the version and `warnings`. `approved_draft_hash`: the platform sets it when a person approved a card that
        showed the draft; a draft that changed since is refused (409 `changed_since_approval`)."""
        from eap_api.services.agents import AgentService

        ctx = current_ctx()
        require_agent(ctx, agent_id)
        aid = uid(agent_id, "agent_id")
        version, _revision = await call_service(
            ctx, AgentService,
            lambda s: s.publish(ctx.tenant_id, ctx.actor.user_id, aid, expected_draft_hash=approved_draft_hash))
        return version

    @tool("agent.archive", manage=True)
    async def agent_archive(agent_id: str, archived: bool = True, force: bool = False) -> dict[str, Any]:
        """Archive (or, with archived=false, unarchive) an agent. Archiving is refused (409) while published
        workflows run the agent, unless force=true."""
        from eap_api.services.agents import AgentService

        ctx = current_ctx()
        require_agent(ctx, agent_id)
        aid = uid(agent_id, "agent_id")
        agent, _revision = await call_service(
            ctx, AgentService, lambda s: s.set_archived(ctx.tenant_id, aid, archived, force if archived else False))
        return agent

    @tool("agent.chat", manage=True, human_only=True, architect=True)
    async def agent_chat(agent_id: str, message: str, conversation_id: str | None = None,
                         wait_seconds: float = CHAT_DEFAULT_WAIT_SECONDS) -> dict[str, Any]:
        """One turn with an agent (its latest published version, for example the built-in Architect). Starts a
        turn in a conversation (a new one unless `conversation_id` continues one), waits at most
        `wait_seconds` (<= 300) and returns {text, run_id, conversation_id, status, display_status, done,
        pending_approvals} (each has `studio_url`, its page in Studio, and `grants.can_approve` false when this
        connection cannot approve it). A run that waits for approval is not done: decide each pending approval with
        approvals.decide, then read the finished run at pydanticos://runs/{run_id}/report (or send the next
        message on the same conversation once it is done). `done` false otherwise means the run goes on.
        Secrets in what comes back are masked. The built-in Architect makes the changes to agents, workflows and their
        schedules (also an existing schedule's time or input); publishing and schedule changes each wait behind an
        approval card."""
        from eap_api.schemas import ConversationCreate, TurnCreate
        from eap_api.service_deps.agents import build_conversation_service
        from eap_api.services.agents import AgentService

        ctx = current_ctx()
        require_agent(ctx, agent_id)
        if len(message.encode("utf-8")) > MAX_CHAT_MESSAGE_BYTES:
            raise McpToolError("payload_too_large", "message must be at most 32 KiB")
        aid = uid(agent_id, "agent_id")
        grant_id = oauth_ids(ctx.principal)[0]

        def conversations(db: Any) -> Any:
            return build_conversation_service(db, ctx.stores[0], ctx.launcher)

        if is_architect_only(ctx.principal):
            # A chat product connected by OAuth talks to the built-in Architect and to nothing else.
            agent, _revision = await call_service(ctx, AgentService, lambda s: s.get(ctx.tenant_id, aid))
            if agent.get("builtin_role") != "architect":
                raise McpToolError("scope_required", "a connected chat product may only talk to the built-in Architect")
        if (grant_id is not None or is_architect_only(ctx.principal)) and conversation_id is not None:
            # A conversation of a grant is continued by that grant only (another grant's is as good as unknown); a key
            # of the architect scope that came through no grant continues none.
            cid = uid(conversation_id, "conversation_id")
            owner_agent, owner_grant = await call_service(ctx, conversations, lambda s: s.owner_of(ctx.tenant_id, cid))
            if grant_id is None or owner_grant != grant_id or owner_agent != str(aid):
                raise not_found("Conversation")

        if conversation_id is None:
            new = _model(ConversationCreate)
            created, _ = await call_service(
                ctx, conversations,
                lambda s: s.create(
                    ctx.tenant_id, ctx.actor.user_id, aid,
                    title=new.title, conversation_id=new.conversation_id, resource_id=new.resource_id,
                    oauth_grant_id=grant_id,
                ),
            )
            conversation_id = created["id"]
        turn = _model(TurnCreate, run_id=uuid.uuid4(), input=message)
        started_run, _created = await call_service(
            ctx, conversations,
            lambda s: s.start_turn(
                ctx.tenant_id, uid(conversation_id, "conversation_id"), run_id=turn.run_id, input_text=turn.input,
                version=turn.version, request_context=turn.request_context, model=turn.model,
                model_settings=turn.model_settings,
            ),
        )
        run_id = str(started_run["id"])
        run, _settled = await wait_for_run(ctx, run_id, min(wait_seconds, MAX_WAIT_SECONDS))
        text, truncated = clip(mask_value(run.get("output")))  # the answer only: the run keeps what it wrote
        terminal = run["status"] in TERMINAL_RUN_STATUSES
        pending: list[dict[str, Any]] = []
        if run.get("display_status") == "waiting_approval":
            listed = await call_service(
                ctx, approvals(ctx),
                lambda s: s.list(ctx.tenant_id, status="pending", kind=None, agent_id=str(aid), cursor=None, limit=100,
                                 masked=True))
            for item in listed["items"]:
                if str(item["run_id"]) == str(run_id):
                    pending.append(pending_approval(item, run_id))
        return {
            "text": text, "text_truncated": truncated, "run_id": run_id, "conversation_id": conversation_id,
            "status": run["status"], "display_status": run["display_status"], "done": terminal,
            "error": mask_value(run.get("error")), "pending_approvals": pending,
        }

    # ------------------------------------------------------------------------------- workflows

    @tool("workflow.save_draft", manage=True)
    async def workflow_save_draft(spec: dict[str, Any], workflow_id: str | None = None) -> dict[str, Any]:
        """Create a workflow from `spec` (a WorkflowSpec), or replace the draft of `workflow_id`."""
        from eap_api.services.workflows import WorkflowService
        from eap_api.workflows.schemas import WorkflowCreate, WorkflowUpdate

        ctx = current_ctx()
        guard_json(spec, "spec")
        if workflow_id is None:
            require_unrestricted(ctx, "create workflows")
            created = _model(WorkflowCreate, spec=spec)
            workflow, _revision = await call_service(ctx, WorkflowService, lambda s: s.create(ctx.tenant_id, created.spec))
            return workflow
        require_workflow(ctx, workflow_id)
        wid = uid(workflow_id, "workflow_id")
        update = _model(WorkflowUpdate, spec=spec)
        async def replace(pre: Any) -> dict[str, Any]:
            workflow, _revision = await call_service(
                ctx, WorkflowService, lambda s: s.replace_draft(ctx.tenant_id, str(wid), update.spec, pre.expected))
            return workflow

        return await call_with_revision(
            ctx, revision_reader(ctx, "workflows", str(wid)), replace, "workflow")

    @tool("workflow.publish", manage=True)
    async def workflow_publish(workflow_id: str, approved_draft_hash: str | None = None) -> dict[str, Any]:
        """Publish the workflow's draft as the next immutable version (409 when it equals the latest).
        `approved_draft_hash`: the platform sets it when a person approved a card that showed the draft; a draft
        that changed since is refused (409 `changed_since_approval`)."""
        from eap_api.mcp_servers.managed import get_mcp_runtime
        from eap_api.service_deps.connections import get_outbound_policy
        from eap_api.service_deps.workflows import build_workflow_service

        ctx = current_ctx()
        require_workflow(ctx, workflow_id)
        wid = str(uid(workflow_id, "workflow_id"))
        # Publishing may list MCP servers, so this service is told how to reach them.
        version, _revision = await call_service(
            ctx, lambda db: build_workflow_service(db, ctx.engine, get_outbound_policy(), get_mcp_runtime()),
            lambda s: s.publish(ctx.tenant_id, ctx.actor.user_id, wid, expected_draft_hash=approved_draft_hash))
        return version

    @tool("workflow.archive", manage=True)
    async def workflow_archive(workflow_id: str, archived: bool = True, force: bool = False) -> dict[str, Any]:
        """Archive (or, with archived=false, unarchive) a workflow, any workflow of the tenant. Archiving
        pauses its schedules and is refused (409 runs_active) while runs are queued or running, unless
        force=true; an archived workflow refuses new runs and schedules (workflow_archived). Unarchiving
        does not resume schedules. Returns the workflow with `archived`, `archived_at`, `paused_schedules`."""
        from eap_api.services.workflows import WorkflowService

        ctx = current_ctx()
        require_workflow(ctx, workflow_id)
        wid = str(uid(workflow_id, "workflow_id"))
        workflow, _revision = await call_service(
            ctx, WorkflowService, lambda s: s.archive(ctx.tenant_id, wid, archived, force))
        return workflow

    @tool("workflow.run.start", manage=True)
    async def workflow_run_start(workflow_id: str, input: dict[str, Any], version: int | None = None,
                                 run_id: str | None = None) -> dict[str, Any]:
        """Start a run of a published workflow version (the latest unless `version`). `run_id` makes a retry
        idempotent. Returns {run_id, status, ...}; follow it with workflow.run.wait and workflow.run.result. An `input`
        copied from a masked read is refused (`mask_in_input`): give the real values."""
        from eap_api.bodies import WorkflowRunCreate

        ctx = current_ctx()
        if is_architect_scoped_run(ctx.principal):  # `ARCHITECT_RUN_CHANGES`: this tool checks the person itself
            await require_connection_person(ctx, workflow_id)
        require_workflow(ctx, workflow_id)
        guard_json(input, "input", max_bytes=32 * 1024)
        refuse_masked(input=input)
        body = _model(WorkflowRunCreate, input=input, version=version, run_id=uid(run_id, "run_id") if run_id else None)
        wid = uid(workflow_id, "workflow_id")
        return await call_service(
            ctx, workflow_runs(ctx), lambda s: s.start(
                ctx.tenant_id, wid, body.input, version=body.version, run_id=body.run_id,
                rerun_of=body.rerun_of, pause_after_each_step=body.pause_after_each_step))

    @tool("workflow.run.cancel", manage=True)
    async def workflow_run_cancel(run_id: str) -> dict[str, Any]:
        """Cancel a workflow run and its whole tree (idempotent)."""
        from eap_api.schemas import RunCancelResponse

        ctx = current_ctx()
        await tenant_run(ctx, run_id, kind="workflow")
        rid = uid(run_id, "run_id")
        return await call_service(
            ctx, workflow_runs(ctx),
            lambda s: RunCancelResponse(**s.cancel(ctx.tenant_id, ctx.actor.user_id, rid)).model_dump())

    @tool("workflow.schedule.set", manage=True)
    async def workflow_schedule_set(workflow_id: str, name: str | None = None, cron: str | None = None,
                                    timezone: str | None = None, input: dict[str, Any] | None = None,
                                    schedule_id: str | None = None, active: bool | None = None) -> dict[str, Any]:
        """Create a schedule (name and cron required; it runs the latest version with `input`), or with
        `schedule_id` change that schedule's fields or pause/resume it with `active`. Reads mask secrets, and an `input`
        that holds the mask is refused (`mask_in_input`): leave `input` out to keep the stored one."""
        from eap_schemas.workflows import WorkflowScheduleSpec, WorkflowScheduleUpdate

        ctx = current_ctx()
        if is_architect_scoped_run(ctx.principal):  # `ARCHITECT_RUN_CHANGES`: this tool checks the person itself
            await require_connection_person(ctx, workflow_id)
        require_workflow(ctx, workflow_id)
        if input is not None:
            guard_json(input, "input", max_bytes=32 * 1024)
            refuse_masked(input=input)
        if schedule_id is None:
            if name is None or cron is None:
                raise McpToolError("invalid", "name and cron are required to create a schedule")
            body = _model(WorkflowScheduleSpec, name=name, cron=cron, timezone=timezone or "UTC", input=input or {})
            wid = str(uid(workflow_id, "workflow_id"))
            created, _revision = await call_service(
                ctx, schedules(ctx), lambda s: s.create(
                    ctx.tenant_id, wid, name=body.name, cron=body.cron, timezone_name=body.timezone,
                    input=body.input))
            return created
        given = {k: v for k, v in (("name", name), ("cron", cron), ("timezone", timezone), ("input", input),
                                   ("active", active)) if v is not None}
        sid = str(uid(schedule_id, "schedule_id"))
        existing, _revision = await call_service(ctx, schedules(ctx), lambda s: s.get(ctx.tenant_id, sid))
        if existing["workflow_id"] != str(uid(workflow_id, "workflow_id")):
            raise McpToolError("not_found", "Schedule not found")
        update = _model(WorkflowScheduleUpdate, **given)

        async def change(pre: Any) -> dict[str, Any]:
            changed, _revision = await call_service(
                ctx, schedules(ctx),
                lambda s: s.update(ctx.tenant_id, sid, update.model_dump(exclude_unset=True), pre.expected))
            return changed

        return await call_with_revision(
            ctx, revision_reader(ctx, "schedules", sid), change, "schedule")

    # ------------------------------------------------------------------------------- knowledge

    @tool("kb.create", manage=True)
    async def kb_create(name: str, embedding_model: str, description: str | None = None,
                        chunking: dict[str, Any] | None = None) -> dict[str, Any]:
        """Create a knowledge base. `embedding_model` must be on the platform's allowlist (kb.list shows the
        models existing bases use)."""
        from eap_api.schemas import KnowledgeBaseCreate
        from eap_api.service_deps.knowledge import knowledge_service_of

        ctx = current_ctx()
        body = _model(KnowledgeBaseCreate, name=name, embedding_model=embedding_model, description=description,
                      chunking=chunking)
        return await call_service(
            ctx, lambda _db: knowledge_service_of(ctx.app, ctx.launcher),
            lambda s: s.create_knowledge_base(
                ctx.tenant_id, name=body.name, description=body.description,
                embedding_model=body.embedding_model, chunking=body.chunking_config()))

    @tool("kb.update", manage=True)
    async def kb_update(kb_id: str, name: str | None = None, description: str | None = None,
                        pdf_images: str | None = None) -> dict[str, Any]:
        """Change a knowledge base; a field left out stays as it is, an empty `description` clears it.
        `pdf_images` (`off`, `embedded` or `pages`) says which images of its PDFs are indexed from now on and
        needs an image-capable embedding model (kb.get `image_capable`); documents already there change with
        kb.reextract. Image embedding costs money: estimate it first (docs/knowledge/images.md)."""
        from eap_api.schemas import KnowledgeBaseUpdate
        from eap_api.service_deps.knowledge import knowledge_service_of

        ctx = current_ctx()
        given = {k: v for k, v in (("name", name), ("description", description), ("pdf_images", pdf_images))
                 if v is not None}
        guard_json(given, "changes", max_bytes=64 * 1024)
        if given.get("description") == "":
            given["description"] = None
        fields = _model(KnowledgeBaseUpdate, **given).model_dump(exclude_unset=True)
        kid = str(uid(kb_id, "kb_id"))
        return await call_service(
            ctx, lambda _db: knowledge_service_of(ctx.app, ctx.launcher),
            lambda s: s.update_knowledge_base(ctx.tenant_id, kid, fields))

    @tool("kb.reextract", manage=True)
    async def kb_reextract(kb_id: str, only_outdated: bool = True) -> dict[str, Any]:
        """Re-extract a knowledge base's documents, each in its own ingest run (embeddings of unchanged
        sections are reused). By default only the outdated ones, including PDFs whose images were not
        extracted with the current `pdf_images` setting; `only_outdated` false re-extracts every document.
        Returns the counts `selected`, `started`, `failed` and at most 100 documents, failed ones first."""
        from eap_api.schemas import ReextractCreate
        from eap_api.service_deps.knowledge import knowledge_service_of

        ctx = current_ctx()
        body = _model(ReextractCreate, only_outdated=only_outdated)
        kid = str(uid(kb_id, "kb_id"))
        out = await call_service(
            ctx, lambda _db: knowledge_service_of(ctx.app, ctx.launcher),
            lambda s: s.reextract_knowledge_base(
                ctx.tenant_id, kid, formats=body.formats, only_outdated=body.only_outdated,
                chunker_version=body.chunker_version, dry_run=body.dry_run))
        documents = sorted(out.pop("documents"), key=lambda d: d.get("status") != "failed")
        out.pop("knowledge_base", None)
        return {**out, "documents": documents[:REEXTRACT_DOCUMENT_LIMIT],
                "documents_truncated": len(documents) > REEXTRACT_DOCUMENT_LIMIT}

    @tool("kb.source.create", manage=True)
    async def kb_source_create(kb_id: str, connection_id: str, name: str, provider: str,
                               config: dict[str, Any] | None = None, kind: str | None = None,
                               enabled: bool = True) -> dict[str, Any]:
        """Add a data source to a knowledge base over a connection (provider = the adapter name, config as that
        adapter validates it)."""
        from eap_api.service_deps.knowledge import kb_source_service_of
        from eap_api.services.kb_sources import SourceCreate, parse_payload

        ctx = current_ctx()
        guard_json(config or {}, "config", max_bytes=64 * 1024, max_depth=6)
        payload: dict[str, Any] = {"connection_id": connection_id, "name": name, "provider": provider,
                                   "config": config or {}, "enabled": enabled}
        if kind is not None:
            payload["kind"] = kind
        view, _revision = await call_service(
            ctx, lambda _db: kb_source_service_of(ctx.app, ctx.launcher),
            lambda s: s.create_source(ctx.tenant_id, str(uid(kb_id, "kb_id")), parse_payload(payload, SourceCreate)))
        return view

    @tool("kb.source.sync", manage=True)
    async def kb_source_sync(kb_id: str, source_id: str, mode: Literal["targeted", "incremental", "full"],
                             part_numbers: list[str] | None = None, restart: bool = False,
                             run_id: str | None = None) -> dict[str, Any]:
        """Start a sync of a data source (the shared launcher: eap_run_store.kb_source_launch.launch_sync).
        Read progress with kb.source.syncs."""
        from eap_api.service_deps.knowledge import kb_source_service_of
        from eap_api.services.kb_sources import SyncCreate, parse_payload

        ctx = current_ctx()
        payload: dict[str, Any] = {"mode": mode, "part_numbers": part_numbers or [], "restart": restart}
        if run_id:
            payload["run_id"] = run_id
        return await call_service(
            ctx, lambda _db: kb_source_service_of(ctx.app, ctx.launcher),
            lambda s: s.start_sync(ctx.tenant_id, str(uid(kb_id, "kb_id")), str(uid(source_id, "source_id")),
                                   parse_payload(payload, SyncCreate), ctx.actor.user_id))

    # ------------------------------------------------------------------------------- settings and MCP servers

    @tool("settings.connection.create", manage=True)
    async def connection_create(name: str, config: dict[str, Any], credential_refs: dict[str, str] | None = None,
                                base_url: str | None = None, kind: str | None = None, enabled: bool = True,
                                service: str | None = None) -> dict[str, Any]:
        """Register a connection to an outside service. `service` names it (a shipped service, a source provider or
        `custom`); without it `config.provider` does. Credentials are
        `secret:<name>` references to secrets stored through Studio; a value is refused, and no tool stores
        or reads a secret."""
        from eap_api.service_deps.connections import build_connection_service

        ctx = current_ctx()
        guard_json(config, "config", max_bytes=64 * 1024, max_depth=6)
        payload: dict[str, Any] = {"name": name, "config": config, "credential_refs": credential_refs or {},
                                   "enabled": enabled}
        for key, value in (("kind", kind), ("base_url", base_url), ("service", service)):
            if value is not None:
                payload[key] = value
        return await call_service(
            ctx, lambda _db: build_connection_service(ctx.engine),
            lambda s: s.create(tenant_id=ctx.tenant_id, payload=payload))

    @tool("mcp.server.install", manage=True)
    async def mcp_server_install(catalog_name: str, package_index: int | None = None, remote_index: int | None = None,
                                 name: str | None = None, env: dict[str, str] | None = None) -> dict[str, Any]:
        """Install a catalog entry for the tenant's agents: a package becomes a managed server (started at
        once), a remote registers as an external one. `env` carries variables the entry declares; a variable
        the entry marks secret must be a `secret:<name>` reference (values are refused, headers are not
        accepted here): store the secret in Studio first."""
        from eap_api.service_deps.connections import build_mcp_catalog_service

        ctx = current_ctx()
        env = env or {}
        entry = None
        if env:
            entry = await call_service(
                ctx, lambda _db: build_mcp_catalog_service(ctx.engine), lambda s: s.get_entry(catalog_name))
        if env and entry is not None:
            index = package_index or 0
            declared = {v.name: v for v in entry.packages[index].environment_variables} if index < len(entry.packages) else {}
            for var, value in env.items():
                spec = declared.get(var)
                if spec is not None and spec.secret and not str(value).startswith("secret:"):
                    raise McpToolError(
                        "secret_value_refused",
                        f"{var} is a secret variable: store it in Studio and pass a secret:<name> reference",
                    )
        payload: dict[str, Any] = {"catalog_name": catalog_name}
        for key, value in (("package_index", package_index), ("remote_index", remote_index), ("name", name)):
            if value is not None:
                payload[key] = value
        if env:
            payload["env"] = env
        from eap_api.mcp_servers.managed import get_mcp_runtime
        from eap_api.service_deps.connections import build_mcp_server_service, get_outbound_policy

        policy, runtime = _override(ctx, get_outbound_policy), _override(ctx, get_mcp_runtime)
        return await call_service(
            ctx, lambda db: build_mcp_server_service(db, ctx.engine, policy, runtime),
            lambda s: s.install_from_catalog(ctx.tenant_id, payload))

    @tool("mcp.server.runtime", manage=True)
    async def mcp_server_runtime(server_id: str, action: Literal["start", "stop", "restart"]) -> dict[str, Any]:
        """Start, stop or restart a managed MCP server's pod; returns the runtime state."""
        from eap_api.mcp_servers.managed import get_mcp_runtime
        from eap_api.service_deps.connections import build_mcp_runtime_service

        ctx = current_ctx()
        runtime = _override(ctx, get_mcp_runtime)
        sid = uid(server_id, "server_id")
        return await call_service(
            ctx, lambda db: build_mcp_runtime_service(db, ctx.engine, runtime),
            lambda s: s.control(ctx.tenant_id, sid, action))

    @tool("mcp.server.connect", manage=True, internal=True)
    async def mcp_server_connect(name: str, url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
        """Add a remote MCP server by URL: https only, header values only as `secret:<name>` references. Only the
        Architect's own run may call it, from its approved `architect.connect_mcp_server`."""
        from eap_api.mcp_servers.managed import get_mcp_runtime
        from eap_api.service_deps.connections import build_mcp_server_service, get_outbound_policy

        ctx = _architect_ctx("mcp.server.connect")
        refuse_masked(url=url)  # mcp.server.list masks a URL's credential
        payload: dict[str, Any] = {"name": name, "url": url}
        if headers:
            payload["headers"] = headers
        policy, runtime = _override(ctx, get_outbound_policy), _override(ctx, get_mcp_runtime)
        return await call_service(
            ctx, lambda db: build_mcp_server_service(db, ctx.engine, policy, runtime),
            lambda s: s.connect_remote(ctx.tenant_id, payload))

    @tool("mcp.server.set_enabled", manage=True, internal=True)
    async def mcp_server_set_enabled(server_id: str, enabled: bool) -> dict[str, Any]:
        """Enable or disable a registered MCP server. Only the Architect's own run may call it, from its approved
        `architect.set_mcp_server_state`."""
        from eap_api.mcp_servers.managed import get_mcp_runtime
        from eap_api.service_deps.connections import build_mcp_server_service, get_outbound_policy

        ctx = _architect_ctx("mcp.server.set_enabled")
        sid = uid(server_id, "server_id")
        policy, runtime = _override(ctx, get_outbound_policy), _override(ctx, get_mcp_runtime)
        return await call_service(
            ctx, lambda db: build_mcp_server_service(db, ctx.engine, policy, runtime),
            lambda s: s.update(ctx.tenant_id, sid, {"enabled": enabled}, None))

    # ------------------------------------------------------------------------------- approvals

    @tool("approvals.decide", manage=True, human_only=True, architect=True)
    async def approvals_decide(run_id: str, kind: Literal["tool", "step"], key: str,
                               decision: Literal["approve", "deny"], comment: str | None = None,
                               resume_data: dict[str, Any] | None = None, card_hash: str | None = None,
                               inputs: Any = None) -> dict[str, Any]:
        """Decide a pending approval: `kind` tool (key = tool_call_id) or step (key = step_id of a workflow
        approval or input step; an input step takes `resume_data` instead of a bare approve). A denial's
        comment reaches the model. An operation card (its item in approvals.list has `card` and `card_hash`) is
        approved with its `card_hash`: without it, or with another, the answer is `card_required` and nothing is
        decided; a denial needs none. Returns {decision, decided_by, notified, ...} (an operation card's also
        has `operation`, what the change came to); 409 when already decided. A card that asks the person for input
        (a secret, a pick, a typed name, a file) is not approved here: the answer is `approve_in_studio` with the
        link. `inputs` is never accepted: a value is typed on the card, never sent through a tool.
        Tier 3 cards need the person they act for, signed in; a key gets `tier3_needs_person`, and so does approving a
        call that connects or installs an MCP server. A refusal a person
        can settle in Studio names the card's `studio_url` in its message."""
        from eap_api.bodies import ApprovalDecision, ResumeSubmission, ToolApprovalDecision

        if inputs is not None:  # refused before anything is read, and never repeated
            raise McpToolError(
                "inputs_not_accepted", "inputs are not accepted here: a person approves a card that asks for input in Studio")
        ctx = current_ctx()
        await tenant_run(ctx, run_id)
        rid = uid(run_id, "run_id")
        if kind == "tool":
            body = _model(ToolApprovalDecision, comment=comment, card_hash=card_hash)
            record = lambda s: s.decide_tool(
                ctx.tenant_id, ctx.actor.user_id, rid, key, "approved" if decision == "approve" else "denied",
                body.comment, body.card_hash)
        elif resume_data is not None:
            guard_json(resume_data, "resume_data", max_bytes=32 * 1024)
            refuse_masked(resume_data=resume_data)
            answer = _model(ResumeSubmission, data=resume_data, comment=comment)
            record = lambda s: s.resume_step(
                ctx.tenant_id, ctx.actor.user_id, rid, key, answer.data, answer.comment)
        else:
            verdict = _model(ApprovalDecision, comment=comment)
            record = lambda s: s.decide_step(
                ctx.tenant_id, ctx.actor.user_id, rid, key, "approved" if decision == "approve" else "rejected",
                verdict.comment)
        try:
            return await call_service(ctx, approvals(ctx), record)
        except McpToolError as exc:
            raise await with_approval_link(ctx, exc, rid, kind, key) from None


def _architect_ctx(tool_name: str) -> Any:
    """The call's context, when it is the Architect's own run (whose worker calls this only after a person approved
    the matching `architect.*` call); `architect_only` for anyone else."""
    ctx = current_ctx()
    if ctx.principal.kind != "architect_run":
        raise McpToolError("architect_only", f"{tool_name} is the Architect's own; use Studio or the REST API")
    return ctx


def _override(ctx: Any, dependency: Any) -> Any:
    """What FastAPI would inject for `dependency` (honours a dependency override)."""
    override = ctx.app.dependency_overrides.get(dependency)
    return (override or dependency)()
