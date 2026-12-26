"""Every declared setting, once. The order here is the order of the generated documentation.

A new `EAP_*` variable the code reads is declared here (scripts/ci/settings.py fails otherwise). A `str` setting has no
rule of its own: where a reader checks more (a URL, a cron, a list), its own startup check stays. A default here is what
an unset or blank variable means to the reader."""

from __future__ import annotations

from eap_schemas.settings.core import Setting, Value
from eap_schemas.workflows import (
    DEFAULT_MAX_STEP_OUTPUT_BYTES,
    MAX_FOREACH_CONCURRENCY,
    MAX_LOOP_DEPTH,
    MAX_LOOP_ITERATIONS,
)

API = ("api",)
WORKER = ("worker",)
BOTH = ("api", "worker")
EVERY_DB = ("api", "worker", "migrate", "cli")
MAX_POOL = 1000
MAX_RETENTION_DAYS = 36_500


def _deploy(section: str, name: str, kind: str, default: Value, processes: tuple[str, ...], description: str,
            **rules) -> Setting:
    return Setting(name, kind, default, processes, "deploy", section, description, **rules)


def _tuning(section: str, name: str, kind: str, default: Value, processes: tuple[str, ...], description: str,
            **rules) -> Setting:
    return Setting(name, kind, default, processes, "tuning", section, description, **rules)


def _dev(section: str, name: str, kind: str, default: Value, processes: tuple[str, ...], description: str,
         **rules) -> Setting:
    return Setting(name, kind, default, processes, "dev", section, description, **rules)


def _pool(prefix: str, label: str, processes: tuple[str, ...], size: int, overflow: int, timeout: float) -> list[Setting]:
    section = "Database pools"
    return [
        _deploy(section, f"{prefix}_POOL_SIZE", "int", size, processes, f"{label}: connections kept open.",
                minimum=1, maximum=MAX_POOL),
        _deploy(section, f"{prefix}_MAX_OVERFLOW", "int", overflow, processes, f"{label}: more connections under load.",
                minimum=0, maximum=MAX_POOL),
        _deploy(section, f"{prefix}_POOL_TIMEOUT_SECONDS", "float", timeout, processes,
                f"{label}: how long a checkout waits for a connection.", above=0),
    ]


def _core() -> list[Setting]:
    s = "Core"
    return [
        _deploy(s, "EAP_DATABASE_URL", "str", None, EVERY_DB, "The application database.", secret=True,
                default_note="required by the API; the others fall back to the development database"),
        _deploy(s, "EAP_DBOS_URL", "str", None, BOTH,
                "The database for durable workflow state; wins over `DBOS_SYSTEM_DATABASE_URL`.", secret=True,
                default_note="`DBOS_SYSTEM_DATABASE_URL`"),
        _deploy(s, "DBOS_SYSTEM_DATABASE_URL", "str", None, BOTH, "The database for durable workflow state.",
                secret=True, default_note="the development database"),
        _deploy(s, "EAP_DBOS_SYSTEM_SCHEMA", "str", "dbos", BOTH, "Schema of the durable workflow state."),
        _deploy(s, "EAP_APP_VERSION", "str", "m1", BOTH,
                "The application version runs belong to. Recovery is bound to it and to the executor id."),
        _deploy(s, "EAP_EXECUTOR_ID", "str", "worker-1", WORKER,
                "A restarted worker recovers the runs its executor id owned; a live worker of the same version takes "
                "over the runs of an executor that stays away."),
        _deploy(s, "EAP_CURRENT_APP_VERSION", "str", None, WORKER,
                "The version new runs go to. A worker of another version only finishes its own runs (no schedules).",
                default_note="the worker's own"),
        _deploy(s, "EAP_WORKER_NEWER_SCHEMA", "choice", "refuse", WORKER,
                "`allow` lets a worker start on a database a later release migrated; `refuse` needs the exact revision.",
                choices=("allow", "refuse")),
        _deploy(s, "EAP_EXECUTOR_STALE_SECONDS", "float", 180.0, WORKER,
                "How long a worker is silent before its runs are taken over; at least three heartbeats.", above=0),
        _deploy(s, "EAP_EXECUTOR_HEARTBEAT_SECONDS", "float", 15.0, WORKER, "How often a worker beats.", above=0),
        _deploy(s, "EAP_EXECUTOR_SWEEP_SECONDS", "float", 30.0, WORKER,
                "How often a worker looks for silent executors.", above=0),
        _deploy(s, "EAP_EXECUTOR_TAKEOVER", "choice", "on", WORKER,
                "`off` stops this worker from taking over others' runs.", choices=("on", "off")),
        _tuning(s, "EAP_STRANDED_RUNS_SCHEDULE", "str", "30 * * * * *", WORKER,
                "How often unfinished runs whose workflow is gone are finished (a cron, seconds first); `off` disables "
                "it."),
        _tuning(s, "EAP_STRANDED_RUNS_GRACE_SECONDS", "int", 300, WORKER,
                "How long a run and its ended (error, cancelled, out of recovery attempts) workflow must be quiet "
                "before the run is finished.", minimum=1),
        _tuning(s, "EAP_STRANDED_RUNS_MISSING_GRACE_SECONDS", "int", 900, WORKER,
                "The same for a run that has no workflow at all.", minimum=1),
        _tuning(s, "EAP_STRANDED_RUNS_LIMIT", "int", 100, WORKER, "Most stranded runs finished per sweep.",
                minimum=1, maximum=1000),
        _tuning(s, "EAP_STRANDED_RUNS_HANDOFF_GRACE_SECONDS", "int", 60, WORKER,
                "How long a recorded run must stay `queued` with no workflow before the sweep launches it as "
                "recorded (a request that died between recording the run and handing it over). Also the pause "
                "between two launch attempts of one run.", minimum=10),
        _tuning(s, "EAP_STRANDED_RUNS_HANDOFF_ATTEMPTS", "int", 3, WORKER,
                "Most launch attempts per recorded run; after them the run is closed as failed once "
                "`EAP_STRANDED_RUNS_MISSING_GRACE_SECONDS` have passed. `0` turns the launch off (such a run is "
                "closed as before).", minimum=0, maximum=20),
        _tuning(s, "EAP_STRANDED_RUNS_HANDOFF_LIMIT", "int", 20, WORKER,
                "Most recorded runs launched per sweep.", minimum=1, maximum=1000),
        _deploy(s, "EAP_SECRETS_KEY", "str", None, BOTH,
                "Key that encrypts stored secrets (base64 of 32 random bytes).", secret=True),
        _deploy(s, "EAP_SECRETS_OLD_KEYS", "str", None, BOTH,
                "Retired keys, still used to decrypt what they encrypted.", secret=True),
        _deploy(s, "EAP_API_INTERNAL_URL", "str", None, WORKER,
                "Where the worker reaches the API (`http://api:8000` in the manifests): the permission check before each "
                "[run subscription delivery](agents/run-subscriptions.md#permissions), and the Architect's control "
                "tools; signed with `EAP_SECRETS_KEY`."),
    ]


def _api_processes() -> list[Setting]:
    s = "API server"
    return [
        _deploy(s, "EAP_API_WORKERS", "int", None, API,
                "Processes of the API container ([API processes](#api-processes)).", minimum=1, maximum=32,
                default_note="from the container's CPU limit"),
        _deploy(s, "EAP_RATE_LIMIT_BACKEND", "choice", "memory", API,
                "`shared` counts rate limits and concurrency caps in the database, across processes and replicas.",
                choices=("memory", "shared"),
                default_note="`memory`; the container entrypoint sets `shared` when it starts more than one process"),
        _deploy(s, "EAP_AUDIT_HASH_SALT", "str", None, API,
                "Salt of the hashed addresses and principals in the audit log and the shared limits.", secret=True),
    ]


def _database() -> list[Setting]:
    s = "Database pools"
    return [
        _deploy(s, "EAP_DATABASE_POOLER", "str", None, BOTH,
                "`host:port` of PgBouncer in transaction mode ([Database connections](#database-connections)).",
                default_note="unset: every pool connects to Postgres"),
        *_pool("EAP_API_DB", "API requests", API, 5, 10, 30.0),
        *_pool("EAP_LIMITS_DB", "API shared limits", API, 2, 3, 2.0),
        _deploy(s, "EAP_API_DBOS_POOL_SIZE", "int", 5, API, "The API's DBOS client (run hand-off), no overflow.",
                minimum=1, maximum=MAX_POOL),
        *_pool("EAP_WORKER_DB", "Worker runs and steps", WORKER, 5, 10, 30.0),
        _deploy(s, "EAP_DBOS_SYS_POOL_SIZE", "int", 20, WORKER, "The worker's DBOS system database pool, no overflow.",
                minimum=1, maximum=MAX_POOL),
        *_pool("EAP_SCHEDULE_TICK_DB", "Worker schedule tick", WORKER, 2, 2, 30.0),
        _deploy(s, "EAP_WORKER_DBOS_CLIENT_POOL_SIZE", "int", 5, WORKER,
                "The worker's DBOS client (source sync), no overflow.", minimum=1, maximum=MAX_POOL),
    ]


def _access() -> list[Setting]:
    s = "Sign-in and access"
    return [
        _deploy(s, "EAP_AUTH_MODE", "str", None, BOTH, "`dev` or `production`.",
                default_note="unset refuses to start"),
        _deploy(s, "EAP_IAM_IDENTITY", "str", None, BOTH, "Identity providers, in order ([Identity and access](iam.md))."),
        _deploy(s, "EAP_IAM_POLICY", "str", None, BOTH, "The one policy engine."),
        _deploy(s, "EAP_IAM_MEMBERSHIP", "str", None, BOTH, "The membership source, at most one."),
        _deploy(s, "EAP_IAM_ALLOW_TRANSITIONAL", "str", None, BOTH,
                "`1` accepts, in production, a policy under which every signed-in user is admin."),
        _deploy(s, "EAP_AGENT_GRANTS_ENFORCE", "bool", None, BOTH,
                "Enforce the [agent and workflow grants](iam.md) at run time. `0` turns it off, with a warning at "
                "start in production under a policy that keeps grants.",
                default_note="on under a policy that keeps grants (`openfga`), off under `openaccess`"),
        _deploy(s, "EAP_STUDIO_AUTH", "str", None, ("studio",),
                "How Studio signs people in: `local`, `oidc`, `zitadel` (a preset of `oidc`) or `access` "
                "([admin account](admin-account.md))."),
        _deploy(s, "EAP_STUDIO_OIDC_ISSUER", "str", None, ("studio",),
                "`oidc`: the identity provider's issuer URL; its `/.well-known/openid-configuration` is read."),
        _deploy(s, "EAP_STUDIO_OIDC_CLIENT_ID", "str", None, ("studio",),
                "`oidc`: the client id of Studio's public client (code + PKCE, no secret)."),
        _deploy(s, "EAP_STUDIO_OIDC_SCOPES", "str", None, ("studio",), "`oidc`: the scopes asked for, space separated.",
                default_note="`openid email profile offline_access`"),
        _deploy(s, "EAP_STUDIO_OIDC_AUTHORIZE_PARAMS", "str", None, ("studio",),
                "`oidc`: extra parameters of the authorize request, as a query string (`name=value&name=value`). One "
                "that the sign-in flow sets itself is refused."),
        _deploy(s, "EAP_STUDIO_OIDC_AUDIENCE", "str", None, ("studio",),
                "`oidc`: the `audience` of the authorize request, for a provider that needs one."),
        _deploy(s, "EAP_REQUIRE_IF_MATCH", "bool", False, API,
                "Refuse (428) a write of a definition that does not send `If-Match`."),
        _deploy(s, "EAP_CORS_LOOPBACK_ORIGINS", "str", None, API,
                "Loopback origins that may call the API from a browser without credentials."),
        _deploy(s, "EAP_AGUI_CORS_ORIGINS", "str", None, API, "Origins that may call the AG-UI routes from a browser."),
    ]


def _plugins() -> list[Setting]:
    s = "Identity plug-ins"
    return [
        _deploy(s, "EAP_LOCAL_AUTH_SIGNING_KEY", "str", None, API,
                "`localadmin`: key that signs sessions ([admin account](admin-account.md)).", secret=True),
        _deploy(s, "EAP_LOCAL_AUTH_SIGNING_KEY_FILE", "str", None, API,
                "`localadmin`: file holding the signing key, when the variable is unset."),
        _deploy(s, "EAP_LOCAL_AUTH_SESSION_HOURS", "int", 12, API, "`localadmin`: how long a session lasts.",
                minimum=1, maximum=720),
        _deploy(s, "EAP_LOCAL_ADMIN_USERNAME", "str", None, API,
                "`localadmin`: with the initial password, creates the account at start."),
        _deploy(s, "EAP_LOCAL_ADMIN_INITIAL_PASSWORD", "str", None, API,
                "`localadmin`: the account's first password.", secret=True),
        _deploy(s, "EAP_LOCAL_ADMIN_TENANT", "str", "studio", API, "`localadmin`: the account's tenant."),
        _deploy(s, "EAP_STUDIO_URL", "str", None, ("api", "studio"),
                "Where people reach Studio. The Architect is told this address, and `link.resolve` checks a pasted link's host against it."),
        _deploy(s, "EAP_ZITADEL_ISSUER", "str", None, BOTH, "`zitadel`: the public issuer, the exact `iss`."),
        _deploy(s, "EAP_ZITADEL_API_URL", "str", None, BOTH, "`zitadel`: where the API calls ZITADEL.",
                default_note="the issuer"),
        _deploy(s, "EAP_ZITADEL_PROJECT_ID", "str", None, BOTH, "`zitadel`: the project whose tokens are accepted."),
        _deploy(s, "EAP_ZITADEL_ORG_TENANT_MAP", "str", None, BOTH, "`zitadel`: which organization is which tenant."),
        _deploy(s, "EAP_ZITADEL_MACHINE_KEY", "str", None, ("api", "worker", "cli"),
                "`zitadel`: service user key, needed for the Members page.", secret=True),
        _deploy(s, "EAP_ZITADEL_PROVISIONER_KEY", "str", None, ("cli",),
                "`zitadel`: key of the platform setup command.", secret=True),
        _deploy(s, "EAP_OPENFGA_URL", "str", None, BOTH, "`openfga`: the server."),
        _deploy(s, "EAP_OPENFGA_STORE_ID", "str", None, BOTH, "`openfga`: the store id the bootstrap prints."),
        _deploy(s, "EAP_OPENFGA_MODEL_ID", "str", None, BOTH, "`openfga`: the authorization model id."),
        _deploy(s, "EAP_OPENFGA_PRESHARED_KEY", "str", None, BOTH, "`openfga`: the server's preshared key.", secret=True),
        _deploy(s, "EAP_OPENFGA_TIMEOUT_SECONDS", "float", 3.0, BOTH, "`openfga`: request timeout.", above=0),
        _deploy(s, "EAP_OPENFGA_LIST_LIMIT", "int", 1000, BOTH,
                "`openfga`: must equal the server's list-objects limit.", minimum=1),
        _deploy(s, "EAP_OPENFGA_BATCH_SIZE", "int", 50, BOTH,
                "`openfga`: checks per batch request (at most 100 are used).", minimum=1),
        _deploy(s, "EAP_CF_ACCESS_TEAM_DOMAIN", "str", None, API, "`cfaccess` (legacy): the Access team domain."),
        _deploy(s, "EAP_CF_ACCESS_AUD", "str", None, API, "`cfaccess` (legacy): the application audiences."),
        _deploy(s, "EAP_CF_ACCESS_TENANT", "str", None, API, "`cfaccess` (legacy): the one tenant of every user."),
        _deploy(s, "EAP_TENANT_REGISTRY", "str", None, API, "`cfaccess` (legacy): the known tenants."),
    ]


def _models() -> list[Setting]:
    s = "Models"
    return [
        _deploy(s, "OPENAI_API_KEY", "str", None, BOTH, "OpenAI, the direct provider.", secret=True),
        _deploy(s, "OPENAI_BASE_URL", "str", None, BOTH, "Another address for the OpenAI API."),
        _deploy(s, "ANTHROPIC_API_KEY", "str", None, BOTH, "Anthropic, the direct provider.", secret=True),
        _deploy(s, "EAP_LITELLM_BASE_URL", "str", None, BOTH,
                "An OpenAI-compatible gateway; its models are `litellm:<model>`.", default_note="`OPENAI_BASE_URL`"),
        _deploy(s, "EAP_LITELLM_API_KEY", "str", None, BOTH, "The gateway's key.", secret=True,
                default_note="`LITELLM_API_KEY`"),
        _deploy(s, "LITELLM_API_KEY", "str", None, BOTH, "The gateway's key, when `EAP_LITELLM_API_KEY` is unset.",
                secret=True),
        _deploy(s, "EAP_MODEL_REQUEST_TIMEOUT_S", "float", 600.0, WORKER,
                "Seconds a model provider may be silent before the run fails `model_timeout`. Streamed output, reasoning "
                "tokens included, counts as progress.", above=0),
        _deploy(s, "EAP_CLOUDFLARE_ACCOUNT_ID", "str", None, BOTH,
                "Cloudflare Workers AI (`cloudflare:` models): the account ([Model providers](guides/model-providers.md))."),
        _deploy(s, "CLOUDFLARE_API_TOKEN", "str", None, BOTH, "Cloudflare API token; wins over the `EAP_` name.",
                secret=True),
        _deploy(s, "EAP_CLOUDFLARE_API_TOKEN", "str", None, BOTH, "Cloudflare API token.", secret=True),
        _deploy(s, "EAP_CLOUDFLARE_GATEWAY_ID", "str", None, BOTH, "Route Workers AI through this AI Gateway."),
        _deploy(s, "EAP_CLOUDFLARE_BASE_URL", "str", None, BOTH, "Another address for the Cloudflare API."),
        _deploy(s, "EAP_ALLOWED_MODELS", "str", None, BOTH,
                "Allowlist of chat models ([Model providers](guides/model-providers.md)).", default_note="`test:*` only"),
        _deploy(s, "EAP_ALLOWED_EMBEDDING_MODELS", "str", None, BOTH,
                "Allowlist of embedding models, `provider:name=<dimensions>`.", default_note="`test:*` only"),
        _deploy(s, "EAP_EMBEDDING_QUERY_INSTRUCTIONS", "str", None, BOTH,
                "JSON: the query instruction of an embedding model."),
        _deploy(s, "EAP_OPENAI_EMBEDDING_API_KEY", "str", None, WORKER, "Key of `openai:` embedding models.",
                secret=True),
        _deploy(s, "EAP_LITELLM_EMBEDDING_BASE_URL", "str", None, WORKER,
                "Another gateway for embeddings; another host needs its own key.", default_note="the chat gateway"),
        _deploy(s, "EAP_LITELLM_EMBEDDING_API_KEY", "str", None, WORKER, "The embedding gateway's key.", secret=True,
                default_note="the chat key"),
        _deploy(s, "EAP_MODEL_PRICES_FILE", "str", None, BOTH, "Price table for cost accounting.",
                default_note="`config/model-prices.json`"),
        _deploy(s, "EAP_ALLOWED_TOOLS", "str", None, BOTH,
                "Built-in tools that may be used. Set and empty allows none.", default_note="unset allows all of them"),
        _deploy(s, "EAP_HTTP_UNSAFE_ALLOW_HOSTS", "str", None, BOTH,
                "Hosts (`host` or `host:port`, comma-separated) the tool [`http.request_unsafe`](tools/http-request-unsafe.md) "
                "may reach, over http or https, private addresses included. **Credentials sent over http are plaintext.** "
                "Development and test deployments only.", default_note="unset: the tool does not exist"),
    ]


def _blobs() -> list[Setting]:
    s = "Blob storage"
    return [
        _deploy(s, "EAP_BLOB_BACKEND", "choice", "fs", BOTH, "Where the bytes live: chat attachments, knowledge base images and moved document originals. `fs` needs one directory that the API and the workers all see.", choices=("fs", "s3")),
        _deploy(s, "EAP_BLOB_DIR", "str", "./.blobs", BOTH, "`fs`: the directory."),
        _deploy(s, "EAP_BLOB_S3_ENDPOINT", "str", None, BOTH, "`s3`: the endpoint."),
        _deploy(s, "EAP_BLOB_S3_BUCKET", "str", None, BOTH, "`s3`: the bucket, which you create."),
        _deploy(s, "EAP_BLOB_S3_REGION", "str", "us-east-1", BOTH, "`s3`: the region."),
        _deploy(s, "EAP_BLOB_S3_ACCESS_KEY", "str", None, BOTH, "`s3`: access key.", secret=True),
        _deploy(s, "EAP_BLOB_S3_SECRET_KEY", "str", None, BOTH, "`s3`: secret key.", secret=True),
        _deploy(s, "EAP_KB_ORIGINAL_RETENTION_DAYS", "int", 30, WORKER,
                "Days a moved document original stays in the blob store after no document names it. It is not in "
                "database backups: keep it longer than the oldest backup you may restore.", minimum=1,
                maximum=MAX_RETENTION_DAYS),
        _deploy(s, "EAP_KB_ORIGINAL_SWEEP_SCHEDULE", "str", "0 45 3 * * *", WORKER,
                "When those originals are deleted (seconds-first cron, UTC); `off` deletes none."),
    ]


def _inbound() -> list[Setting]:
    s = "Inbound surfaces"

    def count(name: str, default: int, description: str) -> Setting:
        return _deploy(s, name, "int", default, API, description, minimum=0)

    return [
        _deploy(s, "EAP_WEBHOOKS_ENABLED", "bool", False, API, "[Inbound webhooks](webhooks.md)."),
        _deploy(s, "EAP_WEBHOOK_BASE_URL", "str", None, API, "The public address of the hook paths."),
        _deploy(s, "EAP_WEBHOOK_PUBLIC", "bool", False, API,
                "Declares the hook paths public; refused with `EAP_AUTH_MODE=dev`."),
        count("EAP_WEBHOOK_IP_RATE_PER_MINUTE", 120, "Webhook requests per client address a minute."),
        _deploy(s, "EAP_TRUSTED_PROXY_CIDRS", "str", None, API,
                "Peers whose `CF-Connecting-IP` is believed ([Expose Studio and the API](expose.md)).",
                default_note="nobody"),
        _deploy(s, "EAP_EXTERNAL_ACCESS_ENABLED", "bool", False, API,
                "[External agents](external-access.md) over MCP and A2A."),
        _deploy(s, "EAP_EXTERNAL_BASE_URL", "str", None, API,
                "The public address external agents use, where a provider sends a person back after "
                "[connecting an account](design/connected-accounts.md), and the public address of the MCP OAuth "
                "authorization server."),
        _deploy(s, "EAP_ACCOUNT_RETURN_URLS", "str", None, API,
                "Pages a connected-account sign-in may end on, `name=https://…` pairs, comma separated (for example "
                "`studio=https://studio.example.com/settings/connected-accounts`). Unset: nobody can connect."),
        count("EAP_EXTERNAL_MAX_ACTIVE_RUNS_PER_CLIENT", 5, "Active external runs of one client."),
        count("EAP_EXTERNAL_MAX_ACTIVE_RUNS_PER_TENANT", 20, "Active external runs of one tenant."),
        count("EAP_EXTERNAL_MAX_RUNS_PER_DAY", 500, "External runs of one client a day."),
        count("EAP_EXTERNAL_REQUESTS_PER_KEY_PER_MINUTE", 120, "External requests per key a minute (0: no limit)."),
        count("EAP_EXTERNAL_IP_RATE_PER_MINUTE", 300,
              "External requests per client address a minute, before any credential is read (0: no limit)."),
        count("EAP_EXTERNAL_CARD_REQUESTS_PER_IP_PER_MINUTE", 60,
              "Unauthenticated Agent Card requests per client address a minute (0: no limit)."),
        count("EAP_EXTERNAL_MAX_CONCURRENT_PER_KEY", 10, "External calls in flight per key."),
        count("EAP_EXTERNAL_MAX_CONCURRENT_GLOBAL", 200, "External calls in flight in total."),
        count("EAP_OTLP_RATE_LIMIT_PER_MINUTE", 600, "OTLP ingest requests per key a minute (0: no limit)."),
        _deploy(s, "EAP_OTLP_FORWARD_ENDPOINT", "str", None, API,
                "Also forward each received OTLP trace request, unchanged, to this collector."),
    ]


def _workflows() -> list[Setting]:
    s = "Workflows, knowledge and memory"
    return [
        _deploy(s, "EAP_WORKFLOW_MAX_RUN_SECONDS", "int", 14 * 24 * 3600, BOTH,
                "The default run deadline, for workflows without `limits.max_run_duration`; the longest single wait of "
                "the workflow is added ([Deadlines and timeouts](workflows/deadlines.md)).", minimum=1),
        _deploy(s, "EAP_WORKFLOW_MAX_STEP_EXECUTIONS", "int", 2000, BOTH,
                "Largest number of step executions one run may need, loops included.", minimum=1, maximum=1_000_000),
        _deploy(s, "EAP_SCHEDULE_TICK", "str", "0 * * * * *", WORKER,
                "How often due schedules are checked (a cron, seconds first); `off` disables them."),
        _deploy(s, "EAP_RUN_SUBSCRIPTIONS_TICK", "str", "*/15 * * * * *", WORKER,
                "How often finished runs are delivered to [run subscriptions](agents/run-subscriptions.md) (a cron, "
                "seconds first); `off` disables delivery."),
        _deploy(s, "EAP_RUN_SUBSCRIPTION_MAX_PER_HOUR", "int", 30, WORKER,
                "Turns one run subscription may start in an hour; for the subscriptions of [child runs]"
                "(agents/communication.md), all of one conversation together. Further runs are skipped.", minimum=1),
        _deploy(s, "EAP_RUN_SUBSCRIPTION_MAX_DEPTH", "int", 3, WORKER,
                "How many subscription turns one chain of runs may pass through.", minimum=1),
        _deploy(s, "EAP_AGENT_REPLY_TIMEOUT_SECONDS", "float", 3600.0, WORKER,
                "How long a child's [question](agents/communication.md) waits for its parent before it goes to a "
                "person.", minimum=1),
        _deploy(s, "EAP_AGENT_MESSAGES_TICK", "str", "*/5 * * * * *", WORKER,
                "How often messages to finished [child runs](agents/communication.md) are delivered (a cron, seconds "
                "first); `off` disables it. Waking a run needs `EAP_API_INTERNAL_URL` and `EAP_SECRETS_KEY`."),
        _deploy(s, "EAP_AGENT_MESSAGE_MAX_TURNS_PER_HOUR", "int", 30, WORKER,
                "Turns messages may start in one conversation in an hour. Further messages are not delivered.",
                minimum=1),
        _deploy(s, "EAP_RUN_QUEUE_WORKER_CONCURRENCY", "int", 32, WORKER,
                "Runs one worker executes at once. Further runs stay queued until a slot is free.",
                minimum=1, maximum=1000),
        _deploy(s, "EAP_RUN_QUEUE_TENANT_CONCURRENCY", "int", 16, WORKER,
                "Of those, runs of one tenant on one worker; at most the worker value. A run waiting for a person, a "
                "`sleep` step or another queued run counts against neither "
                "([worker README](../apps/worker/README.md#the-run-queue)).", minimum=1, maximum=1000,
                default_note="16, or the worker value when that is smaller"),
        _deploy(s, "EAP_KB_MAX_DOCUMENT_BYTES", "int", 5 * 1024 * 1024, BOTH,
                "Largest text document of a knowledge base (the upload's request body).", minimum=1),
        _deploy(s, "EAP_KB_MAX_INGEST_TOKENS", "int", 2_000_000, BOTH,
                "Embedding budget of one ingest run, in uncached tokens.", minimum=1),
        _deploy(s, "EAP_IMAGE_EMBEDDING_MODELS", "str", "test:*", BOTH,
                "Embedding models that take images (`provider:name` or `provider:*`, comma separated). A knowledge base "
                "indexes [images](knowledge/images.md) only with one of them."),
        _deploy(s, "EAP_VISION_MODELS", "str", None, WORKER,
                "Chat models that may be shown a knowledge base image (`view_knowledge_image`), in the same form."),
        _deploy(s, "EAP_PDF_INPUT_MODELS", "str", None, API,
                "Chat models that take a PDF itself, in the same form: your knowledge of your gateway. Only these and "
                "the families the platform knows are sent the file; every other model is sent its "
                "[extracted text](ag-ui.md#attachments-and-feedback)."),
        _deploy(s, "EAP_IMAGE_INPUT_MODELS", "str", None, API,
                "Chat models that take images, in the same form: your knowledge of your gateway, which wins over a "
                "[probe](guides/agents.md#models-and-images). An image attached to a chat is refused for a model "
                "that is not listed here, not a family the platform knows and not found to take images by a probe."),
        _deploy(s, "EAP_MODEL_PROBE_MAX_AGE_DAYS", "int", 30, API,
                "How old a model's [image probe](guides/agents.md#models-and-images) may be before the API probes it "
                "again in the background; `off` probes nothing by itself.", minimum=1, maximum=MAX_RETENTION_DAYS,
                words=("off",)),
        _deploy(s, "EAP_CHAT_PDF_TEXT_MAX_CHARS", "int", 100_000, WORKER,
                "Characters of one attached PDF's extracted text given to a model without PDF input; the rest is cut, "
                "and the text says so.", minimum=1_000, maximum=500_000),
        _deploy(s, "EAP_CHAT_PDF_TEXT_MAX_PAGES", "int", 200, WORKER,
                "Pages of one attached PDF read for that text, from the start.", minimum=1, maximum=2_000),
        _deploy(s, "EAP_TOOL_CALLING_MODELS", "str", None, BOTH,
                "Models that call tools, in the same form: your knowledge of your gateway, which wins over what the "
                "provider reports. It clears the [publish warnings](guides/agents.md#models-and-tools) "
                "`model_cannot_call_tools` and `model_tool_calling_unknown`."),
        _deploy(s, "EAP_KB_IMAGE_MAX_PER_DOCUMENT", "int", 64, WORKER,
                "Images indexed of one document.", minimum=1, maximum=500),
        _deploy(s, "EAP_KB_IMAGE_MAX_BYTES_PER_DOCUMENT", "int", 20 * 1024 * 1024, WORKER,
                "Image bytes indexed of one document.", minimum=1, maximum=40 * 1024 * 1024),
        _deploy(s, "EAP_MEMORY_RETENTION_DAYS", "int", None, WORKER,
                "Delete memory older than this many days; `off` also removes the schedule.", minimum=1,
                maximum=MAX_RETENTION_DAYS, words=("keep", "off"), default_note="unset keeps it"),
        _deploy(s, "EAP_AUDIT_RETENTION_DAYS", "int", 400, BOTH, "Days of audit log kept.", minimum=1,
                maximum=MAX_RETENTION_DAYS, words=("off",)),
        _deploy(s, "EAP_DBOS_HISTORY_RETENTION_DAYS", "int", None, WORKER,
                "Delete the durable [workflow history](configuration.md#workflow-history) of workflows that finished "
                "more than this many days ago (`off` and `keep` delete nothing). Keep it no longer than your memory "
                "retention.", minimum=1, maximum=MAX_RETENTION_DAYS, words=("keep", "off"),
                default_note="unset keeps it"),
        _deploy(s, "EAP_FORGET_SCRUBS_WORKFLOW_HISTORY", "bool", True, WORKER,
                "Forgetting a person's memory, and deleting a conversation, also remove that text from the durable "
                "[workflow history](configuration.md#workflow-history); `0` turns it off."),
        _deploy(s, "EAP_SCORING_JUDGE_DAILY_CALLS", "int", 500, BOTH,
                "Daily cap per tenant on [LLM-judge scorers](evals.md#llm-judge-scorers-on-live-runs): calls (`0` is "
                "off).", minimum=0),
        _deploy(s, "EAP_SCORING_JUDGE_DAILY_COST_USD", "float", None, BOTH, "The same cap in USD.", minimum=0,
                default_note="unset: no cost limit"),
    ]


def _mcp() -> list[Setting]:
    s = "MCP servers"
    return [
        _deploy(s, "EAP_MCP_API_SERVER_CIDRS", "str", None, BOTH,
                "Addresses of the Kubernetes API a managed server's runtime reaches."),
        _deploy(s, "EAP_MCP_API_SERVER_PORTS", "str", None, BOTH, "Its ports.", default_note="443 and 6443"),
        _deploy(s, "EAP_MCP_PLATFORM_NAMESPACE", "str", "pydanticos", BOTH,
                "The namespace this instance runs in; names its MCP cluster roles and tenant namespaces "
                "(`mcp-<namespace>-tenant-*`, `mcp-tenant-*` for the default). Set by `up.sh --namespace`."),
        _deploy(s, "EAP_MCP_API_SERVICE_ACCOUNT", "str", "pydanticos-mcp-api", BOTH, "The API's service account."),
        _deploy(s, "EAP_MCP_WORKER_SERVICE_ACCOUNT", "str", "pydanticos-mcp-worker", BOTH,
                "The worker's service account."),
        _deploy(s, "EAP_MCP_POD_CPU", "str", "1", BOTH, "CPU limit of a managed server's pod."),
        _deploy(s, "EAP_MCP_POD_MEMORY", "str", "1Gi", BOTH, "Memory limit of a managed server's pod."),
        _deploy(s, "EAP_MCP_POD_TMP_SIZE", "str", None, BOTH, "Size of its `/tmp`.",
                default_note="512Mi, within the memory limit"),
        _deploy(s, "EAP_MCP_RUNNER_NODE_IMAGE", "str", None, BOTH, "Image that runs `npm` packages.",
                default_note="the platform's own"),
        _deploy(s, "EAP_MCP_RUNNER_PYTHON_IMAGE", "str", None, BOTH, "Image that runs `pypi` packages.",
                default_note="the platform's own"),
    ]


def _mcp_oauth() -> list[Setting]:
    s = "MCP OAuth"

    def count(name: str, default: int, description: str, minimum: int, maximum: int) -> Setting:
        return _deploy(s, name, "int", default, API, description, minimum=minimum, maximum=maximum)

    return [
        _deploy(s, "EAP_MCP_OAUTH_ENABLED", "bool", False, API,
                "Serve the OAuth authorization server for the MCP control endpoint ([MCP control](mcp-control.md)). "
                "Needs `EAP_AUTH_MODE=production` and `EAP_EXTERNAL_BASE_URL`."),
        _deploy(s, "EAP_MCP_OAUTH_MAX_SCOPES", "str", "mcp architect", API,
                "The most a connection may be granted, a space-separated list of `mcp`, `architect` and `manage`. "
                "A grant above it is narrowed on every request, and a client cannot be allowed to ask for more.",
                members=("mcp", "architect", "manage")),
        _deploy(s, "EAP_MCP_OAUTH_CLIENT_ADMINS", "str", None, API,
                "Subjects (space separated) of the signed-in people who may register, list, edit, disable and delete OAuth clients, "
                "which belong to the platform and not to a tenant. They must also be admins of their tenant. Unset: "
                "nobody can, through the API.", default_note="nobody"),
        count("EAP_MCP_OAUTH_ACCESS_TOKEN_SECONDS", 900, "Lifetime of an access token, in seconds.", 60, 3600),
        count("EAP_MCP_OAUTH_REFRESH_IDLE_DAYS", 30, "A refresh token unused this many days stops working.", 1, 365),
        count("EAP_MCP_OAUTH_GRANT_MAX_DAYS", 90, "A connection ends this many days after it was approved.", 1, 365),
        count("EAP_MCP_OAUTH_MAX_GRANTS_PER_TENANT", 200, "Active connections one tenant may hold.", 1, 100_000),
        count("EAP_MCP_OAUTH_USER_CODE_SECONDS", 600, "How long the short code of a connection request is valid.", 60, 3600),
        count("EAP_MCP_OAUTH_REQUESTS_PER_IP_PER_MINUTE", 60,
              "OAuth requests per client address a minute, before any credential is read (0: no limit).", 0, 100_000),
    ]


def _observability() -> list[Setting]:
    s = "Observability"
    return [
        _deploy(s, "OTEL_EXPORTER_OTLP_ENDPOINT", "str", None, BOTH, "Where traces are exported.",
                default_note="unset turns export off"),
        _deploy(s, "EAP_LOKI_URL", "str", None, API, "Loki server for Studio's log search."),
    ]


def _compose() -> list[Setting]:
    s = "Compose quick start only"
    return [
        _deploy(s, "EAP_STUDIO_PORT", "int", 3000, ("compose",), "Studio's port on this machine."),
        _deploy(s, "EAP_GRAFANA_PORT", "int", 3001, ("compose",), "Grafana's port."),
        _deploy(s, "COMPOSE_PROFILES", "str", None, ("compose",), "`observability` adds the Grafana stack."),
    ]


def _knobs() -> list[Setting]:
    w = "Workflow limits"
    return [
        _tuning(w, "EAP_WORKFLOW_MAX_LOOP_ITERATIONS", "int", 100, BOTH, "Largest bound a loop step may declare.",
                minimum=1, maximum=MAX_LOOP_ITERATIONS),
        _tuning(w, "EAP_WORKFLOW_MAX_RUN_CONCURRENCY", "int", 8, BOTH, "Loop iterations of one run at once.",
                minimum=1, maximum=MAX_FOREACH_CONCURRENCY**MAX_LOOP_DEPTH),
        _tuning(w, "EAP_WORKFLOW_MAX_DEPTH", "int", 5, BOTH, "Levels of sub-workflows below a top run.",
                minimum=1, maximum=10),
        _tuning(w, "EAP_WORKFLOW_MAX_STEP_OUTPUT_BYTES", "int", DEFAULT_MAX_STEP_OUTPUT_BYTES, WORKER,
                "A step's JSON output.", minimum=1),
        _tuning(w, "EAP_WORKFLOW_MAX_CONTEXT_BYTES", "int", 1024 * 1024, WORKER, "All step outputs of one run.",
                minimum=1),
        _tuning(w, "EAP_WORKFLOW_MAX_LOOP_OUTPUT_BYTES", "int", 256 * 1024, WORKER, "A loop step's output.",
                minimum=1),
        _tuning(w, "EAP_WORKFLOW_MAX_LOOP_STATE_BYTES", "int", 16 * 1024, WORKER, "A loop's carried state.",
                minimum=1),
        _tuning("Agent runs", "EAP_MAX_HISTORY_BYTES", "int", 1_000_000, WORKER,
                "Conversation history given to a turn; the oldest whole turns are left out beyond it.", minimum=0),
        _tuning("Knowledge bases", "EAP_KB_EXACT_SEARCH_MAX_CHUNKS", "int", 20_000, BOTH,
                "A knowledge search that can return at most this many chunks is exact; above it the vector index "
                "answers, which is approximate (0 turns exact search off).",
                minimum=0),
        _tuning("MCP servers", "EAP_MCP_IDLE_MINUTES", "int", 30, BOTH,
                "A managed server unused this long is stopped. The API reports it to Studio, so set it for both processes.",
                minimum=1, maximum=7 * 24 * 60),
        _tuning("MCP servers", "EAP_MCP_RUNTIME_SWEEP_SCHEDULE", "str", "0 * * * * *", BOTH,
                "How often idle managed servers are stopped (a cron, seconds first); `off` turns idle stop off. Set it "
                "for both processes: the API tells Studio whether idle stop is on."),
        _tuning("Agent runs", "EAP_WORKFLOW_HISTORY_SCRUB_TICK", "str", "*/30 * * * * *", WORKER,
                "How often the recorded scrubs of forgotten text in the workflow history are carried out (a cron, "
                "seconds first); `off` stops them, and the rows wait."),
        _tuning("Identity and access", "EAP_IAM_LINK_OUTBOX_TICK", "str", "*/5 * * * * *", WORKER,
                "How often the links and unlinks the database recorded for created and deleted resources are delivered "
                "to the policy engine (a cron, seconds first); `off` turns delivery off, and the rows wait. Under a "
                "policy that keeps no links (`openaccess`) they are only removed."),
        _tuning("Identity and access", "EAP_IAM_LINK_RECONCILE_SCHEDULE", "str", "0 40 * * * *", WORKER,
                "How often the links missing in the policy engine are added (a cron, seconds first; also once at "
                "worker start); `off` turns it off. No effect under a policy that keeps no links (`openaccess`)."),
        _dev("Workflow timing", "EAP_WORKFLOW_HOUR_SECONDS", "float", 3600.0, WORKER,
             "Seconds per `timeout_hours` hour; tests shorten it (at least 0.1 is used).", above=0),
        _dev("Workflow timing", "EAP_APPROVAL_POLL_SECONDS", "float", 3600.0, WORKER,
             "The longest single wait for an approval's wake-up (at least 0.1 is used).", above=0),
    ]


SETTINGS: tuple[Setting, ...] = tuple(
    setting
    for group in (
        _core, _api_processes, _database, _access, _plugins, _models, _blobs, _inbound, _workflows, _mcp, _mcp_oauth,
        _observability, _compose, _knobs,
    )
    for setting in group()
)
