"""DBOS application setup for the worker."""

from __future__ import annotations

import logging

from dbos import DBOS, DBOSConfig
from eap_observability import (
    dbos_otel_config,
    install_log_url_redaction,
    otlp_endpoint_from_env,
    setup_logging,
    setup_telemetry,
)
from eap_observability.agents import instrument_pydantic_ai
from eap_run_store import ExecutorStore
from eap_schemas import settings as platform_settings
from eap_schemas.scorers import judge_budget_from_env

from eap_worker.config import (
    KB_INGEST_QUEUE_NAME,
    LEGACY_KB_INGEST_QUEUE_NAME,
    MEMORY_OBSERVE_QUEUE_NAME,
    WorkerSettings,
    check_pool_settings,
    dbos_sys_pool_size,
    kb_ingest_concurrency,
    run_queue_limits,
)
from eap_worker.attachments import configure_blob_store
from eap_worker import run_queue
from eap_worker.executor_takeover import ExecutorLiveness, ExecutorTakeoverConfig, liveness_engine
from eap_worker.restore_quiesce import refuse_while_quiesced
from eap_worker.runtime import configure_runtime

# Importing registers the generic agent, its DBOS steps, the queue and the workflow. This must
# happen before DBOS.launch() so recovery finds every step and workflow by name.
from eap_worker import workflow as _workflow  # noqa: F401
from eap_worker import processors as _processors  # noqa: F401  (eap-moderator, eap.input/output_processors)
from eap_worker import tool_run as _tool_run  # noqa: F401  (eap.tool_run and its steps)
from eap_worker import workflow_run as _workflow_run  # noqa: F401  (eap.workflow_run, eap.workflow_branch)
from eap_worker import kb_ingest as _kb_ingest  # noqa: F401  (eap.kb_ingest and its steps, RM.10)
from eap_worker import observational as _observational  # noqa: F401  (eap-observer, eap.memory_observe*, RM.13)
from eap_worker import retention as _retention  # noqa: F401  (eap.memory_retention and its steps, RM.15)
from eap_worker import attachment_retention as _attachment_retention  # noqa: F401  (eap.attachment_retention)
from eap_worker import kb_original_sweep as _kb_original_sweep  # noqa: F401  (eap.kb_original_sweep)
from eap_worker import audit_retention as _audit_retention  # noqa: F401  (eap.audit_retention, IAM P0b)
from eap_worker import history_retention as _history_retention  # noqa: F401  (eap.history_retention)
from eap_worker import history_scrub as _history_scrub  # noqa: F401  (eap.history_scrub)
from eap_worker import mcp_catalog_mirror as _mcp_catalog_mirror  # noqa: F401  (eap.mcp_catalog_mirror and its steps)
from eap_worker import mcp_runtime_sweep as _mcp_runtime_sweep  # noqa: F401  (eap.mcp_runtime_sweep and its step)
from eap_worker import eval_run as _eval_run  # noqa: F401  (eap.eval_run, its steps and eap-judge, AC.11)
from eap_worker import kb_source_sync as _kb_source_sync  # noqa: F401  (eap.kb_source_sync, its segment child and steps)
from eap_worker import link_outbox as _link_outbox  # noqa: F401  (eap.iam_link_outbox and its step)
from eap_worker import link_reconcile as _link_reconcile  # noqa: F401  (eap.iam_link_reconcile and its step)

APP_NAME = "eap-worker"
log = logging.getLogger("eap_worker.app")

# This process's heartbeat and takeover sweep (eap_worker.executor_takeover), while DBOS is launched.
_liveness: ExecutorLiveness | None = None


def dbos_config(settings: WorkerSettings) -> DBOSConfig:
    config: DBOSConfig = {
        "name": APP_NAME,
        "system_database_url": settings.dbos_system_database_url,
        "dbos_system_schema": settings.dbos_system_schema,
        # Pinned: DBOS only recovers/dequeues workflows whose version matches, and the API
        # enqueues with the same EAP_APP_VERSION.
        "application_version": settings.app_version,
        # Fixed: a restarted worker with the same id recovers its own pending workflows. The workflows
        # of an id that stays away are taken over by another worker (eap_worker.executor_takeover).
        "executor_id": settings.executor_id,
        "run_admin_server": False,
        # DBOS's pool on the system database (always Postgres itself: it listens for notifications and sets session
        # settings). Its overflow (0) and checkout timeout (30 s) are DBOS's own.
        "sys_db_pool_size": dbos_sys_pool_size(),
        # max_executor_threads stays unset (unbounded) on purpose: DBOS runs every workflow's
        # asyncio.to_thread offloads, sync steps, sync workflows and recovery on this one pool, so
        # under a cap a thread waiting for work that needs another thread can stall the worker. The
        # run queue's caps bound the load instead (apps/worker/README.md).
    }
    # DBOS workflow/step spans and DBOS logs, through the providers setup_worker_telemetry installed.
    config.update(dbos_otel_config(otlp_endpoint_from_env()))  # type: ignore[typeddict-item]
    return config


def setup_worker_telemetry() -> bool:
    """Traces (incl. Pydantic AI model requests and tool calls, without content) and logs over OTLP
    when OTEL_EXPORTER_OTLP_ENDPOINT is set; otherwise nothing. Must run before DBOS is constructed."""
    if setup_telemetry("eap-worker") is None:
        return False
    setup_logging("eap-worker")
    instrument_pydantic_ai(include_content=False)
    return True


def launch(settings: WorkerSettings | None = None) -> WorkerSettings:
    """Configure resources (failing fast unless eap_app is at the latest migration), construct DBOS
    and launch it (recovery runs here). `shutdown` undoes it."""
    install_log_url_redaction()  # first: no log line, any library's, carries a URL's query
    settings = settings or WorkerSettings.from_env()
    validate_startup(settings)
    configure_blob_store()  # EAP_BLOB_*: a bad setting fails the start, before DBOS launches
    judge_budget_from_env()  # EAP_SCORING_JUDGE_DAILY_*: likewise
    runtime = configure_runtime(settings)
    # After a restore nothing may be recovered, dequeued or scheduled until an operator releases the platform.
    refuse_while_quiesced(runtime.engine)
    setup_worker_telemetry()
    run_queue.install(DBOS(config=dbos_config(settings)))
    # The first heartbeat comes before DBOS can claim a workflow, so no workflow is ever owned by an
    # executor without a row.
    liveness = _start_heartbeat(settings)
    DBOS.launch()
    if settings.is_current:
        # New work with no version of its own (scheduled workflows) goes to the latest version. A first start registers
        # this version as the latest; one that ran before (a deploy that failed back to it) is promoted again.
        DBOS.set_latest_application_version(settings.app_version)
    # DBOS 3.5 queues are database-backed: declared with register_queue once the system DB is up
    # (Queue(...) can no longer be constructed directly). The DBOSClient enqueues by name.
    # Runs: capped per worker and per tenant, partitioned by tenant (eap_worker.run_queue), plus the
    # previous version's unpartitioned queue so its backlog drains.
    run_queue.register_run_queues(polling_interval_sec=queue_polling_interval())
    # eap.kb_ingest on its own queue, at most EAP_KB_INGEST_CONCURRENCY (2) running per worker, so a
    # bulk upload neither starves agent runs nor floods the embedding provider. Partitioned by tenant
    # and knowledge base (the API's queue_partition_key): any partition limit makes a DBOS queue
    # partitioned, and partition_worker_concurrency = the worker cap restricts nothing by itself, so
    # one knowledge base alone still uses every slot. Each poll visits the partitions with queued
    # runs in random order, so a knowledge base with one upload gets the next free slot about half
    # the time even behind another's bulk import of hundreds.
    concurrency = kb_ingest_concurrency()
    DBOS.register_queue(
        KB_INGEST_QUEUE_NAME,
        worker_concurrency=concurrency,
        partition_worker_concurrency=concurrency,
        polling_interval_sec=queue_polling_interval(),
    )
    # The unpartitioned queue the API used before (its runs carry no partition key, which a
    # partitioned queue never dequeues): still registered, so runs enqueued before the upgrade
    # drain. Nothing new is enqueued here. Every worker polls every queue row in the system
    # database, so removing it takes DBOS.delete_queue, not just this call: apps/worker/README.md.
    DBOS.register_queue(
        LEGACY_KB_INGEST_QUEUE_NAME,
        worker_concurrency=concurrency,
        polling_interval_sec=queue_polling_interval(),
    )
    # eap.memory_observe_run (RM.13): one observer workflow at a time per conversation (the partition
    # key), across all workers, so overlapping observers never pay for a request that cannot be written.
    DBOS.register_queue(
        MEMORY_OBSERVE_QUEUE_NAME,
        partition_concurrency=1,
        polling_interval_sec=queue_polling_interval(),
    )
    if settings.is_current:
        _apply_schedules()
    else:
        # The schedules belong to the current release: an older worker that restarts must not put its own back.
        log.info(
            "application version %s is not the current one (%s): finishing its runs only",
            settings.app_version, settings.current_app_version,
        )
    # Last: a takeover re-enqueues onto the queues registered above.
    liveness.start_sweep()
    return settings


def _apply_schedules() -> None:
    # eap.memory_retention (RM.15): scheduled when EAP_MEMORY_RETENTION_* is set, removed on =off.
    _retention.apply_retention_schedule()
    # eap.attachment_retention: unsent uploads expire (EAP_ATTACHMENT_ORPHAN_HOURS, default 24 h); on by default.
    _attachment_retention.apply_attachment_retention_schedule()
    # eap.kb_original_sweep: knowledge base originals no document names are deleted after EAP_KB_ORIGINAL_RETENTION_DAYS.
    _kb_original_sweep.apply_kb_original_sweep_schedule()
    # eap.audit_retention: audit_log rows older than EAP_AUDIT_RETENTION_DAYS (default 400) are pruned daily.
    _audit_retention.apply_audit_retention_schedule()
    # eap.history_retention: old finished workflows are deleted when EAP_DBOS_HISTORY_RETENTION_DAYS is set.
    _history_retention.apply_history_retention_schedule()
    # eap.history_scrub: every 30 s; removes forgotten text from workflow history (EAP_FORGET_SCRUBS_WORKFLOW_HISTORY).
    _history_scrub.apply_history_scrub_schedule()
    # eap.mcp_catalog_mirror: hourly by default, removed on EAP_MCP_CATALOG_SCHEDULE=off.
    _mcp_catalog_mirror.apply_catalog_schedule()
    # eap.mcp_runtime_sweep: every minute, removed on EAP_MCP_RUNTIME_SWEEP_SCHEDULE=off.
    _mcp_runtime_sweep.apply_runtime_sweep_schedule()
    # eap.iam_link_outbox: every 5 s by default; delivers the links and unlinks the database recorded.
    _link_outbox.apply_link_outbox_schedule()
    # eap.iam_link_reconcile: hourly and once now, under a policy engine that keeps links.
    _link_reconcile.apply_link_reconcile_schedule()


def _start_heartbeat(settings: WorkerSettings) -> ExecutorLiveness:
    global _liveness
    _stop_liveness()
    config = ExecutorTakeoverConfig.from_env()
    liveness = ExecutorLiveness(
        ExecutorStore(liveness_engine(settings.app_database_url, config)),
        scope=settings.dbos_system_schema,
        app_version=settings.app_version,
        executor_id=settings.executor_id,
        config=config,
    )
    liveness.beat()  # a failure here fails the start
    liveness.start_heartbeat()
    _liveness = liveness
    return liveness


def _stop_liveness() -> None:
    global _liveness
    if _liveness is not None:
        _liveness.stop()
        _liveness.store.engine.dispose()
        _liveness = None


def shutdown() -> None:
    """Stop DBOS, then the heartbeat (last: this process owns its workflows until DBOS is gone)."""
    DBOS.destroy(destroy_registry=False)
    _stop_liveness()


def validate_startup(settings: WorkerSettings) -> None:
    """Fail at start (before DBOS launches or recovers anything) on settings that would otherwise
    first fail inside a step: the ingest caps, the ingest queue's concurrency, the exact-search
    fallback cap, the reflector input cap, the retention and MCP catalog mirror settings and the embedding gateway pairing. Raises ValueError (RetentionConfigError and CatalogMirrorConfigError are)."""
    from eap_run_store.knowledge import check_exact_search_max_chunks

    from eap_worker.config import embedding_endpoint_problem

    from eap_iam import log_enforcement_warning
    from eap_schemas.tools import unsafe_http_hosts
    from eap_secrets.outbound import log_dev_allow_hosts_warning, log_unsafe_hosts_warning

    log_enforcement_warning()  # explicit EAP_AGENT_GRANTS_ENFORCE=0 in production under a grant-keeping policy
    mode = (platform_settings.get("EAP_AUTH_MODE") or "").strip().lower()
    log_dev_allow_hosts_warning(production=mode == "production")  # a non-empty EAP_MCP_DEV_ALLOW_HOSTS
    log_unsafe_hosts_warning(unsafe_http_hosts(), production=mode == "production")  # likewise; a typo fails here
    _kb_ingest.validate_settings()
    _observational.max_active_observation_tokens()
    check_exact_search_max_chunks()
    kb_ingest_concurrency()
    run_queue_limits()
    _retention.RetentionConfig.from_env()
    _attachment_retention.AttachmentRetentionConfig.from_env()
    _audit_retention.AuditRetentionConfig.from_env()
    _history_retention.HistoryRetentionConfig.from_env()
    _history_scrub.HistoryScrubConfig.from_env()
    _mcp_catalog_mirror.CatalogMirrorConfig.from_env()
    _mcp_runtime_sweep.RuntimeSweepConfig.from_env()
    _link_outbox.LinkOutboxConfig.from_env()
    _link_reconcile.LinkReconcileConfig.from_env()
    queue_polling_interval()
    check_pool_settings()
    ExecutorTakeoverConfig.from_env()
    problem = embedding_endpoint_problem(settings)
    if problem is not None:
        raise ValueError(problem)
    # Last, so the checks above keep their own errors: every declared setting the worker reads (eap_schemas.settings).
    platform_settings.validate("worker")


def queue_polling_interval() -> float:
    import os

    return float(os.environ.get("EAP_QUEUE_POLL_SECONDS", "1.0"))
