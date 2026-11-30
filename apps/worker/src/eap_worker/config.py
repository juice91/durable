"""Worker settings, read from the environment."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field

from eap_run_store.pools import PoolSettings, pool_size_from_env, pooler_from_env
from eap_schemas import settings as platform_settings
from eap_schemas.embedding_policy import EmbeddingModelPolicy
from eap_schemas.models_policy import ModelPolicy

# Runs are queued on eap_schemas.run_queue.RUN_QUEUE_NAME, partitioned by tenant (eap_worker.run_queue).
RUN_QUEUE_WORKER_CONCURRENCY_ENV = "EAP_RUN_QUEUE_WORKER_CONCURRENCY"
RUN_QUEUE_TENANT_CONCURRENCY_ENV = "EAP_RUN_QUEUE_TENANT_CONCURRENCY"
DEFAULT_RUN_QUEUE_WORKER_CONCURRENCY = 32
DEFAULT_RUN_QUEUE_TENANT_CONCURRENCY = 16
MAX_RUN_QUEUE_CONCURRENCY = 1000
WORKFLOW_NAME = "eap.agent_run"
# Tool test runs (POST /tools/{tool_id}/runs), on the same queue: eap_worker.tool_run.
TOOL_WORKFLOW_NAME = "eap.tool_run"
# Workflow runs (POST /workflows/{id}/runs), on the same queue: eap_worker.workflow_run. Parallel
# branches run as child workflows of WORKFLOW_BRANCH_NAME (never enqueued by the API).
WORKFLOW_RUN_NAME = "eap.workflow_run"
WORKFLOW_BRANCH_NAME = "eap.workflow_branch"
# One iteration of a loop step (loops D5/D6): a child workflow of the run (or of an enclosing
# iteration), workflow id `{run_id}:loop:{S}` (eap_schemas.workflow_scope.iteration_workflow_id).
WORKFLOW_ITERATION_NAME = "eap.workflow_iteration"
# Workflow loop knobs (loops D10): recorded key -> (environment variable, default). Read once by
# eap.start_workflow_run into the run's `limits`. A run (or branch) started before the loops
# milestone has a recorded `limits` WITHOUT these keys, so every reader uses
# `limits.get(key, WORKFLOW_LOOP_LIMIT_DEFAULTS[key][1])` and only on loop paths.
# The defaults are literals, equal to the declarations of eap_schemas.settings (a test holds them): a recovered run falls
# back to them, so a change to one is a change of the workflow layout, which does not follow the registry.
WORKFLOW_LOOP_LIMIT_DEFAULTS: dict[str, tuple[str, int]] = {
    "max_loop_iterations": ("EAP_WORKFLOW_MAX_LOOP_ITERATIONS", 100),
    "max_step_executions": ("EAP_WORKFLOW_MAX_STEP_EXECUTIONS", 2000),
    "max_run_concurrency": ("EAP_WORKFLOW_MAX_RUN_CONCURRENCY", 8),
    "max_loop_output_bytes": ("EAP_WORKFLOW_MAX_LOOP_OUTPUT_BYTES", 256 * 1024),
    "max_loop_state_bytes": ("EAP_WORKFLOW_MAX_LOOP_STATE_BYTES", 16 * 1024),
}
DELTA_CHANNEL = "eap_run_deltas"
# Knowledge base ingest and reindex runs (eap.kb_ingest) have their own queue, so a bulk upload never
# holds agent-run slots and never sends more than EAP_KB_INGEST_CONCURRENCY embedding workloads at
# once from one worker. The API (apps/api launcher.KB_INGEST_QUEUE_NAME) enqueues on exactly this
# name. Runs enqueued on the run queue before the split still run there.
#
# RAG P1 follow-up: the queue is partitioned by tenant and knowledge base
# (`eap_schemas.knowledge.kb_ingest_partition_key`), so one knowledge base's bulk import cannot
# starve another's uploads: the worker visits the partitions with queued runs in random order on
# every poll, still at most EAP_KB_INGEST_CONCURRENCY running per worker in total. A DBOS queue is
# partitioned or not, so it has a new name; LEGACY_KB_INGEST_QUEUE_NAME is the old unpartitioned
# queue, still registered (same concurrency; every worker polls it) so runs enqueued before the upgrade drain.
KB_INGEST_QUEUE_NAME = "eap-kb-ingest-fair"
LEGACY_KB_INGEST_QUEUE_NAME = "eap-kb-ingest"
KB_INGEST_CONCURRENCY_ENV = "EAP_KB_INGEST_CONCURRENCY"
# Post-turn observational memory (RM.13) runs as its own workflow, eap.memory_observe_run, enqueued by
# the turn's eap.agent_run on this partitioned queue with the conversation id as partition key and at
# most ONE running per partition (globally). So observer runs of one conversation never overlap: a
# later turn's observer plans from a snapshot that already holds the earlier one's observation, and
# never pays for a request whose write would lose the race (`observation_conflict`).
MEMORY_OBSERVE_QUEUE_NAME = "eap-memory-observe"
MEMORY_OBSERVE_WORKFLOW_NAME = "eap.memory_observe_run"
DEFAULT_KB_INGEST_CONCURRENCY = 2

# The worker's database pools (docs/configuration.md, "Database connections"). The heartbeat's pool is not listed: it
# holds one connection for the heartbeat and one for the takeover sweep (eap_worker.executor_takeover).
APP_DB_POOL_PREFIX = "EAP_WORKER_DB"
DEFAULT_APP_DB_POOL = PoolSettings(pool_size=5, max_overflow=10, pool_timeout=30.0)
SCHEDULE_TICK_POOL_PREFIX = "EAP_SCHEDULE_TICK_DB"
DEFAULT_SCHEDULE_TICK_POOL = PoolSettings(pool_size=2, max_overflow=2, pool_timeout=30.0)
DEFAULT_DBOS_SYS_POOL_SIZE = 20  # DBOS's own default; it opens one more connection for LISTEN
DEFAULT_DBOS_CLIENT_POOL_SIZE = 5


def schedule_tick_pool() -> PoolSettings:
    return PoolSettings.from_env(SCHEDULE_TICK_POOL_PREFIX, DEFAULT_SCHEDULE_TICK_POOL)


def dbos_sys_pool_size() -> int:
    return pool_size_from_env("EAP_DBOS_SYS_POOL_SIZE", DEFAULT_DBOS_SYS_POOL_SIZE)


def dbos_client_pool_size() -> int:
    return pool_size_from_env("EAP_WORKER_DBOS_CLIENT_POOL_SIZE", DEFAULT_DBOS_CLIENT_POOL_SIZE)


def check_pool_settings() -> None:
    """Raise PoolSettingsError (a ValueError) for a pool or pooler variable that cannot be used."""
    PoolSettings.from_env(APP_DB_POOL_PREFIX, DEFAULT_APP_DB_POOL)
    schedule_tick_pool()
    dbos_sys_pool_size()
    dbos_client_pool_size()
    pooler_from_env()

_DEFAULT_APP_DB = "postgresql+psycopg://eap_app:eap_app_password@localhost:54329/eap_app"
_DEFAULT_DBOS_DB = "postgresql://eap_dbos:eap_dbos_password@localhost:54329/eap_dbos"

# Model requests (chat, judges, moderation, memory): the most a provider may be silent. Generous, for slow local
# models that read a long prompt before their first token.
MODEL_TIMEOUT_ENV = "EAP_MODEL_REQUEST_TIMEOUT_S"
DEFAULT_MODEL_TIMEOUT_S = 600.0
# Embedding requests (RM.6): caps on one provider request; a larger call is split into several.
DEFAULT_EMBEDDING_MAX_BATCH_INPUTS = 32
DEFAULT_EMBEDDING_MAX_BATCH_TOKENS = 16_384  # approximate tokens, ceil(len / 4)
DEFAULT_EMBEDDING_TIMEOUT_S = 120.0
# The pre-turn recall query (RM.14) runs before the model: its own short per-attempt deadline.
DEFAULT_RECALL_TIMEOUT_S = 8.0


def _positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = int(raw)
    if value < 1:
        raise ValueError(f"{name} must be a positive integer, got {raw!r}")
    return value


def _positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = float(raw)
    if not value > 0:
        raise ValueError(f"{name} must be positive, got {raw!r}")
    return value


def _positive_seconds(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not (value > 0 and math.isfinite(value)):
        raise ValueError(f"{name} must be a positive number of seconds, got {raw!r}")
    return value


@dataclass(frozen=True)
class WorkerSettings:
    app_database_url: str
    dbos_system_database_url: str
    dbos_system_schema: str
    app_version: str
    executor_id: str
    allowed_tools: frozenset[str] | None
    litellm_base_url: str | None
    litellm_api_key: str | None = field(repr=False)  # secret: never in repr/logs
    # Platform model allowlist (EAP_ALLOWED_MODELS); default `test:*` only.
    allowed_models: ModelPolicy = field(default_factory=lambda: ModelPolicy.parse(None))
    # Embedding model allowlist (EAP_ALLOWED_EMBEDDING_MODELS + EAP_EMBEDDING_QUERY_INSTRUCTIONS);
    # default `test:*` only. Checked before every embedding call.
    allowed_embedding_models: EmbeddingModelPolicy = field(default_factory=lambda: EmbeddingModelPolicy.parse(None))
    # `litellm:*` embedding models may sit behind another gateway URL or virtual key than chat;
    # each falls back to the chat value (litellm_base_url / litellm_api_key) when unset.
    litellm_embedding_base_url: str | None = None
    litellm_embedding_api_key: str | None = field(default=None, repr=False)  # secret
    # The most a model request may be silent (EAP_MODEL_REQUEST_TIMEOUT_S): the wait for a streamed response's first
    # output, and the provider client's wait for each chunk after it (or for a whole non-streamed answer).
    model_timeout_s: float = DEFAULT_MODEL_TIMEOUT_S
    # `cloudflare:*`: Workers AI, optionally through AI Gateway. The token is a secret.
    cloudflare_api_token: str | None = field(default=None, repr=False)
    cloudflare_account_id: str | None = None
    cloudflare_gateway_id: str | None = None
    cloudflare_base_url: str | None = None
    embedding_max_batch_inputs: int = DEFAULT_EMBEDDING_MAX_BATCH_INPUTS
    embedding_max_batch_tokens: int = DEFAULT_EMBEDDING_MAX_BATCH_TOKENS
    embedding_timeout_s: float = DEFAULT_EMBEDDING_TIMEOUT_S
    recall_timeout_s: float = DEFAULT_RECALL_TIMEOUT_S
    # The packaged system manifest (the image copies it; EAP_SYSTEM_MANIFEST_PATH). None: the checkout's own file.
    system_manifest_path: str | None = None
    # The application version new runs go to (EAP_CURRENT_APP_VERSION). None: this worker's own. A worker of another
    # version only finishes the runs of its version (versioned deploys, apps/worker/README.md).
    current_app_version: str | None = None
    # EAP_WORKER_NEWER_SCHEMA=allow: start on a database a later release has migrated.
    allow_newer_schema: bool = False

    @property
    def is_current(self) -> bool:
        return self.current_app_version is None or self.current_app_version == self.app_version

    @classmethod
    def from_env(cls) -> "WorkerSettings":
        allowed = os.environ.get("EAP_ALLOWED_TOOLS")
        return cls(
            app_database_url=os.environ.get("EAP_DATABASE_URL", _DEFAULT_APP_DB),
            # EAP_DBOS_URL is what the API uses; DBOS_SYSTEM_DATABASE_URL is the .env.example name.
            dbos_system_database_url=os.environ.get(
                "EAP_DBOS_URL", os.environ.get("DBOS_SYSTEM_DATABASE_URL", _DEFAULT_DBOS_DB)
            ),
            dbos_system_schema=os.environ.get("EAP_DBOS_SYSTEM_SCHEMA", "dbos"),
            app_version=os.environ.get("EAP_APP_VERSION", "m1"),
            executor_id=os.environ.get("EAP_EXECUTOR_ID", "worker-1"),
            allowed_tools=(
                frozenset(t.strip() for t in allowed.split(",") if t.strip()) if allowed is not None else None
            ),
            litellm_base_url=platform_settings.get("EAP_LITELLM_BASE_URL") or platform_settings.get("OPENAI_BASE_URL"),
            # Never logged or printed; see apps/worker/.env.example for how to load it.
            litellm_api_key=platform_settings.get("EAP_LITELLM_API_KEY") or platform_settings.get("LITELLM_API_KEY"),
            allowed_models=ModelPolicy.from_env(),
            model_timeout_s=_positive_seconds(MODEL_TIMEOUT_ENV, DEFAULT_MODEL_TIMEOUT_S),
            allowed_embedding_models=EmbeddingModelPolicy.from_env(),
            litellm_embedding_base_url=platform_settings.get("EAP_LITELLM_EMBEDDING_BASE_URL"),
            litellm_embedding_api_key=platform_settings.get("EAP_LITELLM_EMBEDDING_API_KEY"),
            cloudflare_api_token=platform_settings.get("CLOUDFLARE_API_TOKEN") or platform_settings.get("EAP_CLOUDFLARE_API_TOKEN"),
            cloudflare_account_id=platform_settings.get("EAP_CLOUDFLARE_ACCOUNT_ID"),
            cloudflare_gateway_id=platform_settings.get("EAP_CLOUDFLARE_GATEWAY_ID"),
            cloudflare_base_url=platform_settings.get("EAP_CLOUDFLARE_BASE_URL"),
            embedding_max_batch_inputs=_positive_int(
                "EAP_EMBEDDING_MAX_BATCH_INPUTS", DEFAULT_EMBEDDING_MAX_BATCH_INPUTS
            ),
            embedding_max_batch_tokens=_positive_int(
                "EAP_EMBEDDING_MAX_BATCH_TOKENS", DEFAULT_EMBEDDING_MAX_BATCH_TOKENS
            ),
            embedding_timeout_s=_positive_float("EAP_EMBEDDING_TIMEOUT_S", DEFAULT_EMBEDDING_TIMEOUT_S),
            recall_timeout_s=_positive_float("EAP_RECALL_TIMEOUT_S", DEFAULT_RECALL_TIMEOUT_S),
            system_manifest_path=os.environ.get("EAP_SYSTEM_MANIFEST_PATH") or None,
            current_app_version=(os.environ.get("EAP_CURRENT_APP_VERSION") or "").strip() or None,
            allow_newer_schema=_newer_schema(os.environ.get("EAP_WORKER_NEWER_SCHEMA")),
        )


def _newer_schema(raw: str | None) -> bool:
    value = (raw or "").strip().lower() or "refuse"
    if value not in ("allow", "refuse"):
        raise ValueError(f"EAP_WORKER_NEWER_SCHEMA must be 'allow' or 'refuse', not {raw!r}")
    return value == "allow"


def embedding_endpoint_problem(settings: WorkerSettings) -> str | None:
    """Why `litellm:*` embedding calls would fail on configuration alone, or None. A separate
    EAP_LITELLM_EMBEDDING_BASE_URL needs its own key (the chat key is never sent to another host);
    checked at worker start, not first at an embedding call."""
    embed_url = settings.litellm_embedding_base_url
    chat_url = settings.litellm_base_url
    if embed_url and embed_url.rstrip("/") != (chat_url or "").rstrip("/") and not settings.litellm_embedding_api_key:
        return "EAP_LITELLM_EMBEDDING_API_KEY is required when EAP_LITELLM_EMBEDDING_BASE_URL is set to another host"
    return None


def kb_ingest_concurrency() -> int:
    """At most this many eap.kb_ingest runs at once per worker process (EAP_KB_INGEST_CONCURRENCY, default 2)."""
    return _positive_int(KB_INGEST_CONCURRENCY_ENV, DEFAULT_KB_INGEST_CONCURRENCY)


def run_queue_limits() -> tuple[int, int]:
    """(runs per worker, runs of one tenant per worker) of the run queue. Both 1 to
    MAX_RUN_QUEUE_CONCURRENCY, the tenant cap at most the worker cap; the default tenant cap shrinks to a
    smaller worker cap. ValueError naming the variable."""
    worker = _bounded_int(RUN_QUEUE_WORKER_CONCURRENCY_ENV, DEFAULT_RUN_QUEUE_WORKER_CONCURRENCY, MAX_RUN_QUEUE_CONCURRENCY)
    tenant = _bounded_int(RUN_QUEUE_TENANT_CONCURRENCY_ENV, min(DEFAULT_RUN_QUEUE_TENANT_CONCURRENCY, worker), worker)
    return worker, tenant


def _bounded_int(name: str, default: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} must be an integer from 1 to {maximum}, got {raw!r}")
    return value


# RAG P1 (P1.A3): the extraction sandbox (eap_worker.extract_sandbox). Its limits are the shared
# EAP_KB_* extraction settings (eap_knowledge.ExtractLimits: CPU seconds, memory MB, concurrency,
# PDF pages, the YAML/JSON cap), read here once per call so tests can change them.
# The child's JSON result is read up to this many bytes; more kills it (extract_output_too_large).
EXTRACT_MAX_OUTPUT_BYTES = 64 * 1024 * 1024


def extract_limits():  # -> eap_knowledge.ExtractLimits
    """The extraction limits from the environment (ValueError naming a bad variable)."""
    from eap_knowledge import ExtractLimits

    return ExtractLimits.from_env(os.environ)
