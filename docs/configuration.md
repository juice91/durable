# Configuration

Settings are environment variables of the API and the worker. The Compose quick start reads them from `.env`
([the example file](../.env.example)); the development stack also reads `.dev.env`, and
[the development example](../.dev.env.example) documents many more settings with their defaults. On Kubernetes they come
from the ConfigMap and Secrets in `deploy/k8s`.

Never commit keys. The Compose quick start generates the platform's own secrets itself.

## How values are read

Each setting is declared once, with its type and bounds, in `eap_schemas.settings`; the tables below are generated from
those declarations (`uv run python scripts/ci/settings_registry.py --write`, checked in CI). An unset or blank variable
means the default. The API and the worker check every declared setting they read when they start: a value outside its
rule stops the process, with a message that names the variable and the rule and never the value. Not every variable is
declared yet; the others are read where they are used.

## Deployment settings

What an operator must or may set. Internal knobs are in [Tuning settings](configuration-tuning.md).

<!-- generated:deployment-settings:begin (scripts/ci/settings_registry.py --write; do not edit) -->

### Core

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `EAP_DATABASE_URL` | API, worker, migrations, command line | required by the API; the others fall back to the development database | The application database. **Secret.** |
| `EAP_DBOS_URL` | API, worker | `DBOS_SYSTEM_DATABASE_URL` | The database for durable workflow state; wins over `DBOS_SYSTEM_DATABASE_URL`. **Secret.** |
| `DBOS_SYSTEM_DATABASE_URL` | API, worker | the development database | The database for durable workflow state. **Secret.** |
| `EAP_DBOS_SYSTEM_SCHEMA` | API, worker | `dbos` | Schema of the durable workflow state. |
| `EAP_APP_VERSION` | API, worker | `m1` | The application version runs belong to. Recovery is bound to it and to the executor id. |
| `EAP_EXECUTOR_ID` | worker | `worker-1` | A restarted worker recovers the runs its executor id owned; a live worker of the same version takes over the runs of an executor that stays away. |
| `EAP_CURRENT_APP_VERSION` | worker | the worker's own | The version new runs go to. A worker of another version only finishes its own runs (no schedules). |
| `EAP_WORKER_NEWER_SCHEMA` | worker | `refuse` | `allow` lets a worker start on a database a later release migrated; `refuse` needs the exact revision. |
| `EAP_EXECUTOR_STALE_SECONDS` | worker | `180` | How long a worker is silent before its runs are taken over; at least three heartbeats. |
| `EAP_EXECUTOR_HEARTBEAT_SECONDS` | worker | `15` | How often a worker beats. |
| `EAP_EXECUTOR_SWEEP_SECONDS` | worker | `30` | How often a worker looks for silent executors. |
| `EAP_EXECUTOR_TAKEOVER` | worker | `on` | `off` stops this worker from taking over others' runs. |
| `EAP_SECRETS_KEY` | API, worker | unset | Key that encrypts stored secrets (base64 of 32 random bytes). **Secret.** |
| `EAP_SECRETS_OLD_KEYS` | API, worker | unset | Retired keys, still used to decrypt what they encrypted. **Secret.** |
| `EAP_API_INTERNAL_URL` | worker | unset | Where the worker reaches the API (`http://api:8000` in the manifests): the permission check before each [run subscription delivery](agents/run-subscriptions.md#permissions), and the Architect's control tools; signed with `EAP_SECRETS_KEY`. |

### API server

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `EAP_API_WORKERS` | API | from the container's CPU limit | Processes of the API container ([API processes](#api-processes)). |
| `EAP_RATE_LIMIT_BACKEND` | API | `memory`; the container entrypoint sets `shared` when it starts more than one process | `shared` counts rate limits and concurrency caps in the database, across processes and replicas. |
| `EAP_AUDIT_HASH_SALT` | API | unset | Salt of the hashed addresses and principals in the audit log and the shared limits. **Secret.** |

### Database pools

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `EAP_DATABASE_POOLER` | API, worker | unset: every pool connects to Postgres | `host:port` of PgBouncer in transaction mode ([Database connections](#database-connections)). |
| `EAP_API_DB_POOL_SIZE` | API | `5` | API requests: connections kept open. |
| `EAP_API_DB_MAX_OVERFLOW` | API | `10` | API requests: more connections under load. |
| `EAP_API_DB_POOL_TIMEOUT_SECONDS` | API | `30` | API requests: how long a checkout waits for a connection. |
| `EAP_LIMITS_DB_POOL_SIZE` | API | `2` | API shared limits: connections kept open. |
| `EAP_LIMITS_DB_MAX_OVERFLOW` | API | `3` | API shared limits: more connections under load. |
| `EAP_LIMITS_DB_POOL_TIMEOUT_SECONDS` | API | `2` | API shared limits: how long a checkout waits for a connection. |
| `EAP_API_DBOS_POOL_SIZE` | API | `5` | The API's DBOS client (run hand-off), no overflow. |
| `EAP_WORKER_DB_POOL_SIZE` | worker | `5` | Worker runs and steps: connections kept open. |
| `EAP_WORKER_DB_MAX_OVERFLOW` | worker | `10` | Worker runs and steps: more connections under load. |
| `EAP_WORKER_DB_POOL_TIMEOUT_SECONDS` | worker | `30` | Worker runs and steps: how long a checkout waits for a connection. |
| `EAP_DBOS_SYS_POOL_SIZE` | worker | `20` | The worker's DBOS system database pool, no overflow. |
| `EAP_SCHEDULE_TICK_DB_POOL_SIZE` | worker | `2` | Worker schedule tick: connections kept open. |
| `EAP_SCHEDULE_TICK_DB_MAX_OVERFLOW` | worker | `2` | Worker schedule tick: more connections under load. |
| `EAP_SCHEDULE_TICK_DB_POOL_TIMEOUT_SECONDS` | worker | `30` | Worker schedule tick: how long a checkout waits for a connection. |
| `EAP_WORKER_DBOS_CLIENT_POOL_SIZE` | worker | `5` | The worker's DBOS client (source sync), no overflow. |

### Sign-in and access

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `EAP_AUTH_MODE` | API, worker | unset refuses to start | `dev` or `production`. |
| `EAP_IAM_IDENTITY` | API, worker | unset | Identity providers, in order ([Identity and access](iam.md)). |
| `EAP_IAM_POLICY` | API, worker | unset | The one policy engine. |
| `EAP_IAM_MEMBERSHIP` | API, worker | unset | The membership source, at most one. |
| `EAP_IAM_ALLOW_TRANSITIONAL` | API, worker | unset | `1` accepts, in production, a policy under which every signed-in user is admin. |
| `EAP_AGENT_GRANTS_ENFORCE` | API, worker | on under a policy that keeps grants (`openfga`), off under `openaccess` | Enforce the [agent and workflow grants](iam.md) at run time. `0` turns it off, with a warning at start in production under a policy that keeps grants. |
| `EAP_STUDIO_AUTH` | Studio | unset | How Studio signs people in: `local`, `oidc`, `zitadel` (a preset of `oidc`) or `access` ([admin account](admin-account.md)). |
| `EAP_STUDIO_OIDC_ISSUER` | Studio | unset | `oidc`: the identity provider's issuer URL; its `/.well-known/openid-configuration` is read. |
| `EAP_STUDIO_OIDC_CLIENT_ID` | Studio | unset | `oidc`: the client id of Studio's public client (code + PKCE, no secret). |
| `EAP_STUDIO_OIDC_SCOPES` | Studio | `openid email profile offline_access` | `oidc`: the scopes asked for, space separated. |
| `EAP_STUDIO_OIDC_AUTHORIZE_PARAMS` | Studio | unset | `oidc`: extra parameters of the authorize request, as a query string (`name=value&name=value`). One that the sign-in flow sets itself is refused. |
| `EAP_STUDIO_OIDC_AUDIENCE` | Studio | unset | `oidc`: the `audience` of the authorize request, for a provider that needs one. |
| `EAP_REQUIRE_IF_MATCH` | API | `off` | Refuse (428) a write of a definition that does not send `If-Match`. |
| `EAP_CORS_LOOPBACK_ORIGINS` | API | unset | Loopback origins that may call the API from a browser without credentials. |
| `EAP_AGUI_CORS_ORIGINS` | API | unset | Origins that may call the AG-UI routes from a browser. |

### Identity plug-ins

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `EAP_LOCAL_AUTH_SIGNING_KEY` | API | unset | `localadmin`: key that signs sessions ([admin account](admin-account.md)). **Secret.** |
| `EAP_LOCAL_AUTH_SIGNING_KEY_FILE` | API | unset | `localadmin`: file holding the signing key, when the variable is unset. |
| `EAP_LOCAL_AUTH_SESSION_HOURS` | API | `12` | `localadmin`: how long a session lasts. |
| `EAP_LOCAL_ADMIN_USERNAME` | API | unset | `localadmin`: with the initial password, creates the account at start. |
| `EAP_LOCAL_ADMIN_INITIAL_PASSWORD` | API | unset | `localadmin`: the account's first password. **Secret.** |
| `EAP_LOCAL_ADMIN_TENANT` | API | `studio` | `localadmin`: the account's tenant. |
| `EAP_STUDIO_URL` | API, Studio | unset | Where people reach Studio. The Architect is told this address, and `link.resolve` checks a pasted link's host against it. |
| `EAP_ZITADEL_ISSUER` | API, worker | unset | `zitadel`: the public issuer, the exact `iss`. |
| `EAP_ZITADEL_API_URL` | API, worker | the issuer | `zitadel`: where the API calls ZITADEL. |
| `EAP_ZITADEL_PROJECT_ID` | API, worker | unset | `zitadel`: the project whose tokens are accepted. |
| `EAP_ZITADEL_ORG_TENANT_MAP` | API, worker | unset | `zitadel`: which organization is which tenant. |
| `EAP_ZITADEL_MACHINE_KEY` | API, worker, command line | unset | `zitadel`: service user key, needed for the Members page. **Secret.** |
| `EAP_ZITADEL_PROVISIONER_KEY` | command line | unset | `zitadel`: key of the platform setup command. **Secret.** |
| `EAP_OPENFGA_URL` | API, worker | unset | `openfga`: the server. |
| `EAP_OPENFGA_STORE_ID` | API, worker | unset | `openfga`: the store id the bootstrap prints. |
| `EAP_OPENFGA_MODEL_ID` | API, worker | unset | `openfga`: the authorization model id. |
| `EAP_OPENFGA_PRESHARED_KEY` | API, worker | unset | `openfga`: the server's preshared key. **Secret.** |
| `EAP_OPENFGA_TIMEOUT_SECONDS` | API, worker | `3` | `openfga`: request timeout. |
| `EAP_OPENFGA_LIST_LIMIT` | API, worker | `1000` | `openfga`: must equal the server's list-objects limit. |
| `EAP_OPENFGA_BATCH_SIZE` | API, worker | `50` | `openfga`: checks per batch request (at most 100 are used). |
| `EAP_CF_ACCESS_TEAM_DOMAIN` | API | unset | `cfaccess` (legacy): the Access team domain. |
| `EAP_CF_ACCESS_AUD` | API | unset | `cfaccess` (legacy): the application audiences. |
| `EAP_CF_ACCESS_TENANT` | API | unset | `cfaccess` (legacy): the one tenant of every user. |
| `EAP_TENANT_REGISTRY` | API | unset | `cfaccess` (legacy): the known tenants. |

### Models

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `OPENAI_API_KEY` | API, worker | unset | OpenAI, the direct provider. **Secret.** |
| `OPENAI_BASE_URL` | API, worker | unset | Another address for the OpenAI API. |
| `ANTHROPIC_API_KEY` | API, worker | unset | Anthropic, the direct provider. **Secret.** |
| `EAP_LITELLM_BASE_URL` | API, worker | `OPENAI_BASE_URL` | An OpenAI-compatible gateway; its models are `litellm:<model>`. |
| `EAP_LITELLM_API_KEY` | API, worker | `LITELLM_API_KEY` | The gateway's key. **Secret.** |
| `LITELLM_API_KEY` | API, worker | unset | The gateway's key, when `EAP_LITELLM_API_KEY` is unset. **Secret.** |
| `EAP_MODEL_REQUEST_TIMEOUT_S` | worker | `600` | Seconds a model provider may be silent before the run fails `model_timeout`. Streamed output, reasoning tokens included, counts as progress. |
| `EAP_CLOUDFLARE_ACCOUNT_ID` | API, worker | unset | Cloudflare Workers AI (`cloudflare:` models): the account ([Model providers](guides/model-providers.md)). |
| `CLOUDFLARE_API_TOKEN` | API, worker | unset | Cloudflare API token; wins over the `EAP_` name. **Secret.** |
| `EAP_CLOUDFLARE_API_TOKEN` | API, worker | unset | Cloudflare API token. **Secret.** |
| `EAP_CLOUDFLARE_GATEWAY_ID` | API, worker | unset | Route Workers AI through this AI Gateway. |
| `EAP_CLOUDFLARE_BASE_URL` | API, worker | unset | Another address for the Cloudflare API. |
| `EAP_ALLOWED_MODELS` | API, worker | `test:*` only | Allowlist of chat models ([Model providers](guides/model-providers.md)). |
| `EAP_ALLOWED_EMBEDDING_MODELS` | API, worker | `test:*` only | Allowlist of embedding models, `provider:name=<dimensions>`. |
| `EAP_EMBEDDING_QUERY_INSTRUCTIONS` | API, worker | unset | JSON: the query instruction of an embedding model. |
| `EAP_OPENAI_EMBEDDING_API_KEY` | worker | unset | Key of `openai:` embedding models. **Secret.** |
| `EAP_LITELLM_EMBEDDING_BASE_URL` | worker | the chat gateway | Another gateway for embeddings; another host needs its own key. |
| `EAP_LITELLM_EMBEDDING_API_KEY` | worker | the chat key | The embedding gateway's key. **Secret.** |
| `EAP_MODEL_PRICES_FILE` | API, worker | `config/model-prices.json` | Price table for cost accounting. |
| `EAP_ALLOWED_TOOLS` | API, worker | unset allows all of them | Built-in tools that may be used. Set and empty allows none. |
| `EAP_HTTP_UNSAFE_ALLOW_HOSTS` | API, worker | unset: the tool does not exist | Hosts (`host` or `host:port`, comma-separated) the tool [`http.request_unsafe`](tools/http-request-unsafe.md) may reach, over http or https, private addresses included. **Credentials sent over http are plaintext.** Development and test deployments only. |

### Blob storage

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `EAP_BLOB_BACKEND` | API, worker | `fs` | Where the bytes live: chat attachments, knowledge base images and moved document originals. `fs` needs one directory that the API and the workers all see. |
| `EAP_BLOB_DIR` | API, worker | `./.blobs` | `fs`: the directory. |
| `EAP_BLOB_S3_ENDPOINT` | API, worker | unset | `s3`: the endpoint. |
| `EAP_BLOB_S3_BUCKET` | API, worker | unset | `s3`: the bucket, which you create. |
| `EAP_BLOB_S3_REGION` | API, worker | `us-east-1` | `s3`: the region. |
| `EAP_BLOB_S3_ACCESS_KEY` | API, worker | unset | `s3`: access key. **Secret.** |
| `EAP_BLOB_S3_SECRET_KEY` | API, worker | unset | `s3`: secret key. **Secret.** |
| `EAP_KB_ORIGINAL_RETENTION_DAYS` | worker | `30` | Days a moved document original stays in the blob store after no document names it. It is not in database backups: keep it longer than the oldest backup you may restore. |
| `EAP_KB_ORIGINAL_SWEEP_SCHEDULE` | worker | `0 45 3 * * *` | When those originals are deleted (seconds-first cron, UTC); `off` deletes none. |

### Inbound surfaces

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `EAP_WEBHOOKS_ENABLED` | API | `off` | [Inbound webhooks](webhooks.md). |
| `EAP_WEBHOOK_BASE_URL` | API | unset | The public address of the hook paths. |
| `EAP_WEBHOOK_PUBLIC` | API | `off` | Declares the hook paths public; refused with `EAP_AUTH_MODE=dev`. |
| `EAP_WEBHOOK_IP_RATE_PER_MINUTE` | API | `120` | Webhook requests per client address a minute. |
| `EAP_TRUSTED_PROXY_CIDRS` | API | nobody | Peers whose `CF-Connecting-IP` is believed ([Expose Studio and the API](expose.md)). |
| `EAP_EXTERNAL_ACCESS_ENABLED` | API | `off` | [External agents](external-access.md) over MCP and A2A. |
| `EAP_EXTERNAL_BASE_URL` | API | unset | The public address external agents use, where a provider sends a person back after [connecting an account](design/connected-accounts.md), and the public address of the MCP OAuth authorization server. |
| `EAP_ACCOUNT_RETURN_URLS` | API | unset | Pages a connected-account sign-in may end on, `name=https://…` pairs, comma separated (for example `studio=https://studio.example.com/settings/connected-accounts`). Unset: nobody can connect. |
| `EAP_EXTERNAL_MAX_ACTIVE_RUNS_PER_CLIENT` | API | `5` | Active external runs of one client. |
| `EAP_EXTERNAL_MAX_ACTIVE_RUNS_PER_TENANT` | API | `20` | Active external runs of one tenant. |
| `EAP_EXTERNAL_MAX_RUNS_PER_DAY` | API | `500` | External runs of one client a day. |
| `EAP_EXTERNAL_REQUESTS_PER_KEY_PER_MINUTE` | API | `120` | External requests per key a minute (0: no limit). |
| `EAP_EXTERNAL_IP_RATE_PER_MINUTE` | API | `300` | External requests per client address a minute, before any credential is read (0: no limit). |
| `EAP_EXTERNAL_CARD_REQUESTS_PER_IP_PER_MINUTE` | API | `60` | Unauthenticated Agent Card requests per client address a minute (0: no limit). |
| `EAP_EXTERNAL_MAX_CONCURRENT_PER_KEY` | API | `10` | External calls in flight per key. |
| `EAP_EXTERNAL_MAX_CONCURRENT_GLOBAL` | API | `200` | External calls in flight in total. |
| `EAP_OTLP_RATE_LIMIT_PER_MINUTE` | API | `600` | OTLP ingest requests per key a minute (0: no limit). |
| `EAP_OTLP_FORWARD_ENDPOINT` | API | unset | Also forward each received OTLP trace request, unchanged, to this collector. |

### Workflows, knowledge and memory

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `EAP_WORKFLOW_MAX_RUN_SECONDS` | API, worker | `1209600` | The default run deadline, for workflows without `limits.max_run_duration`; the longest single wait of the workflow is added ([Deadlines and timeouts](workflows/deadlines.md)). |
| `EAP_WORKFLOW_MAX_STEP_EXECUTIONS` | API, worker | `2000` | Largest number of step executions one run may need, loops included. |
| `EAP_SCHEDULE_TICK` | worker | `0 * * * * *` | How often due schedules are checked (a cron, seconds first); `off` disables them. |
| `EAP_RUN_SUBSCRIPTIONS_TICK` | worker | `*/15 * * * * *` | How often finished runs are delivered to [run subscriptions](agents/run-subscriptions.md) (a cron, seconds first); `off` disables delivery. |
| `EAP_RUN_SUBSCRIPTION_MAX_PER_HOUR` | worker | `30` | Turns one run subscription may start in an hour; for the subscriptions of [child runs](agents/communication.md), all of one conversation together. Further runs are skipped. |
| `EAP_RUN_SUBSCRIPTION_MAX_DEPTH` | worker | `3` | How many subscription turns one chain of runs may pass through. |
| `EAP_AGENT_REPLY_TIMEOUT_SECONDS` | worker | `3600` | How long a child's [question](agents/communication.md) waits for its parent before it goes to a person. |
| `EAP_AGENT_MESSAGES_TICK` | worker | `*/5 * * * * *` | How often messages to finished [child runs](agents/communication.md) are delivered (a cron, seconds first); `off` disables it. Waking a run needs `EAP_API_INTERNAL_URL` and `EAP_SECRETS_KEY`. |
| `EAP_AGENT_MESSAGE_MAX_TURNS_PER_HOUR` | worker | `30` | Turns messages may start in one conversation in an hour. Further messages are not delivered. |
| `EAP_RUN_QUEUE_WORKER_CONCURRENCY` | worker | `32` | Runs one worker executes at once. Further runs stay queued until a slot is free. |
| `EAP_RUN_QUEUE_TENANT_CONCURRENCY` | worker | 16, or the worker value when that is smaller | Of those, runs of one tenant on one worker; at most the worker value. A run waiting for a person, a `sleep` step or another queued run counts against neither ([worker README](../apps/worker/README.md#the-run-queue)). |
| `EAP_KB_MAX_DOCUMENT_BYTES` | API, worker | `5242880` | Largest text document of a knowledge base (the upload's request body). |
| `EAP_KB_MAX_INGEST_TOKENS` | API, worker | `2000000` | Embedding budget of one ingest run, in uncached tokens. |
| `EAP_IMAGE_EMBEDDING_MODELS` | API, worker | `test:*` | Embedding models that take images (`provider:name` or `provider:*`, comma separated). A knowledge base indexes [images](knowledge/images.md) only with one of them. |
| `EAP_VISION_MODELS` | worker | unset | Chat models that may be shown a knowledge base image (`view_knowledge_image`), in the same form. |
| `EAP_PDF_INPUT_MODELS` | API | unset | Chat models that take a PDF itself, in the same form: your knowledge of your gateway. Only these and the families the platform knows are sent the file; every other model is sent its [extracted text](ag-ui.md#attachments-and-feedback). |
| `EAP_IMAGE_INPUT_MODELS` | API | unset | Chat models that take images, in the same form: your knowledge of your gateway, which wins over a [probe](guides/agents.md#models-and-images). An image attached to a chat is refused for a model that is not listed here, not a family the platform knows and not found to take images by a probe. |
| `EAP_MODEL_PROBE_MAX_AGE_DAYS` | API | `30` | How old a model's [image probe](guides/agents.md#models-and-images) may be before the API probes it again in the background; `off` probes nothing by itself. |
| `EAP_CHAT_PDF_TEXT_MAX_CHARS` | worker | `100000` | Characters of one attached PDF's extracted text given to a model without PDF input; the rest is cut, and the text says so. |
| `EAP_CHAT_PDF_TEXT_MAX_PAGES` | worker | `200` | Pages of one attached PDF read for that text, from the start. |
| `EAP_TOOL_CALLING_MODELS` | API, worker | unset | Models that call tools, in the same form: your knowledge of your gateway, which wins over what the provider reports. It clears the [publish warnings](guides/agents.md#models-and-tools) `model_cannot_call_tools` and `model_tool_calling_unknown`. |
| `EAP_KB_IMAGE_MAX_PER_DOCUMENT` | worker | `64` | Images indexed of one document. |
| `EAP_KB_IMAGE_MAX_BYTES_PER_DOCUMENT` | worker | `20971520` | Image bytes indexed of one document. |
| `EAP_MEMORY_RETENTION_DAYS` | worker | unset keeps it | Delete memory older than this many days; `off` also removes the schedule. |
| `EAP_AUDIT_RETENTION_DAYS` | API, worker | `400` | Days of audit log kept. |
| `EAP_DBOS_HISTORY_RETENTION_DAYS` | worker | unset keeps it | Delete the durable [workflow history](configuration.md#workflow-history) of workflows that finished more than this many days ago (`off` and `keep` delete nothing). Keep it no longer than your memory retention. |
| `EAP_FORGET_SCRUBS_WORKFLOW_HISTORY` | worker | `on` | Forgetting a person's memory, and deleting a conversation, also remove that text from the durable [workflow history](configuration.md#workflow-history); `0` turns it off. |
| `EAP_SCORING_JUDGE_DAILY_CALLS` | API, worker | `500` | Daily cap per tenant on [LLM-judge scorers](evals.md#llm-judge-scorers-on-live-runs): calls (`0` is off). |
| `EAP_SCORING_JUDGE_DAILY_COST_USD` | API, worker | unset: no cost limit | The same cap in USD. |

### MCP servers

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `EAP_MCP_API_SERVER_CIDRS` | API, worker | unset | Addresses of the Kubernetes API a managed server's runtime reaches. |
| `EAP_MCP_API_SERVER_PORTS` | API, worker | 443 and 6443 | Its ports. |
| `EAP_MCP_PLATFORM_NAMESPACE` | API, worker | `pydanticos` | The namespace this instance runs in; names its MCP cluster roles and tenant namespaces (`mcp-<namespace>-tenant-*`, `mcp-tenant-*` for the default). Set by `up.sh --namespace`. |
| `EAP_MCP_API_SERVICE_ACCOUNT` | API, worker | `pydanticos-mcp-api` | The API's service account. |
| `EAP_MCP_WORKER_SERVICE_ACCOUNT` | API, worker | `pydanticos-mcp-worker` | The worker's service account. |
| `EAP_MCP_POD_CPU` | API, worker | `1` | CPU limit of a managed server's pod. |
| `EAP_MCP_POD_MEMORY` | API, worker | `1Gi` | Memory limit of a managed server's pod. |
| `EAP_MCP_POD_TMP_SIZE` | API, worker | 512Mi, within the memory limit | Size of its `/tmp`. |
| `EAP_MCP_RUNNER_NODE_IMAGE` | API, worker | the platform's own | Image that runs `npm` packages. |
| `EAP_MCP_RUNNER_PYTHON_IMAGE` | API, worker | the platform's own | Image that runs `pypi` packages. |

### MCP OAuth

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `EAP_MCP_OAUTH_ENABLED` | API | `off` | Serve the OAuth authorization server for the MCP control endpoint ([MCP control](mcp-control.md)). Needs `EAP_AUTH_MODE=production` and `EAP_EXTERNAL_BASE_URL`. |
| `EAP_MCP_OAUTH_MAX_SCOPES` | API | `mcp architect` | The most a connection may be granted, a space-separated list of `mcp`, `architect` and `manage`. A grant above it is narrowed on every request, and a client cannot be allowed to ask for more. |
| `EAP_MCP_OAUTH_CLIENT_ADMINS` | API | nobody | Subjects (space separated) of the signed-in people who may register, list, edit, disable and delete OAuth clients, which belong to the platform and not to a tenant. They must also be admins of their tenant. Unset: nobody can, through the API. |
| `EAP_MCP_OAUTH_ACCESS_TOKEN_SECONDS` | API | `900` | Lifetime of an access token, in seconds. |
| `EAP_MCP_OAUTH_REFRESH_IDLE_DAYS` | API | `30` | A refresh token unused this many days stops working. |
| `EAP_MCP_OAUTH_GRANT_MAX_DAYS` | API | `90` | A connection ends this many days after it was approved. |
| `EAP_MCP_OAUTH_MAX_GRANTS_PER_TENANT` | API | `200` | Active connections one tenant may hold. |
| `EAP_MCP_OAUTH_USER_CODE_SECONDS` | API | `600` | How long the short code of a connection request is valid. |
| `EAP_MCP_OAUTH_REQUESTS_PER_IP_PER_MINUTE` | API | `60` | OAuth requests per client address a minute, before any credential is read (0: no limit). |

### Observability

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | API, worker | unset turns export off | Where traces are exported. |
| `EAP_LOKI_URL` | API | unset | Loki server for Studio's log search. |

### Compose quick start only

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `EAP_STUDIO_PORT` | Compose | `3000` | Studio's port on this machine. |
| `EAP_GRAFANA_PORT` | Compose | `3001` | Grafana's port. |
| `COMPOSE_PROFILES` | Compose | unset | `observability` adds the Grafana stack. |

<!-- generated:deployment-settings:end -->

## Workflow history

The worker's durable engine (DBOS) records, in its system database, each workflow's input, the result of every step and
the output: prompts, answers, recalled messages, memory notes, retrieved passages and tool results. This is separate
from the application tables that Studio and the API read, and [memory retention](../apps/worker/README.md#settings-rag-and-memory)
does not reach it. Two independent settings do; either works without the other.

| Setting | Default | What it removes |
| --- | --- | --- |
| `EAP_DBOS_HISTORY_RETENTION_DAYS` | unset: keep everything | Whole workflow histories, by age |
| `EAP_FORGET_SCRUBS_WORKFLOW_HISTORY` | on | The text that forgetting memory or deleting a conversation removes, from the history of the runs concerned |

Both are read by the worker; configure every worker alike.

### History retention

With `EAP_DBOS_HISTORY_RETENTION_DAYS` set (1 to 36500), `eap.history_retention` runs hourly and deletes the history of
workflows that succeeded, errored or were cancelled more than that many days ago, at most 20 000 a run in batches of
200. It keeps every unfinished workflow, every workflow under an unfinished parent and every workflow of a run that is
not finished. `keep`, `off` or unset delete nothing and remove the schedule (unlike memory retention, where an unset
worker leaves another worker's schedule alone). A workflow that exhausted its recovery attempts is never deleted.

### Scrub on forget

Forgetting a person's memory and deleting a conversation record the affected runs in the same transaction. Every 30
seconds (`EAP_WORKFLOW_HISTORY_SCRUB_TICK`) the worker replaces the matching history with the marker
`eap:history-scrubbed`:

- forgetting without `include_conversations`: the results of the steps that can hold memory text (memory and recall,
  model responses, tool calls, processors, scoring). The turn's own input and history stay, as they do in the
  application tables. The same for every run that wrote a [shared memory record](memory/shared-memory.md#deleting-a-persons-data)
  the forget deletes, wherever it ran.
- forgetting with `include_conversations`, and deleting a conversation: every input, step result, output, event, stream
  and message of those runs' workflows.

A run with a workflow still unfinished is retried later (30 s, doubling to an hour); so is a scrub that failed. Rows
wait while no worker runs the tick. `0` turns the option off: recorded rows are then removed and no history is touched,
and turning it on again does not reach back. Runs of their own started by a run (sub-agents, child workflows) are not
scrubbed, as the application tables keep them (unless they wrote a deleted shared record), and nor is a run elsewhere
that only recalled one. Deleting a single note or observation is an edit, not a forget.

### What you give up

Studio's runs, steps, traces and test results come from the application database and stay. For a run whose history was
deleted or scrubbed:

- DBOS's own tools can no longer show its step results, and cannot fork or resume it from a step (deleted: not at all;
  scrubbed: the steps hold the marker). The platform's **re-run** starts a new run from the application database.
- A run whose history was deleted no longer shows the **Recovered** marker, and its recovery count reads 0.
- Retrying a request with the `run_id` of a finished run answers the recorded run and starts nothing.
- Backups of the DBOS database made earlier still hold the text until they expire.

History retention and memory retention are separate settings. Keep history no longer than memory
(`EAP_DBOS_HISTORY_RETENTION_DAYS` at most `EAP_MEMORY_RETENTION_DAYS`), or expired memory text outlives its expiry in
the history: memory retention records nothing to scrub.

Both sweeps report counts only, as the workflow's result and in the worker log.

## Hosts that may use plain http

Two lists, both unset by default and meant for development and test deployments, open plain http and private addresses
to named hosts: `EAP_MCP_DEV_ALLOW_HOSTS` (MCP servers and the outbound policy) and `EAP_HTTP_UNSAFE_ALLOW_HOSTS` (only
the tool [`http.request_unsafe`](tools/http-request-unsafe.md)). The risk is the same for both: credentials sent to a
listed host over http travel in plaintext, and the guard against private addresses is bypassed for that host, so
whoever can use it can reach whatever answers there. The API and the worker log a warning at start for a non-empty list,
louder under `EAP_AUTH_MODE=production`; they do not refuse to start. See
[Outbound policy](../packages/secrets/README.md#outbound-policy-eap_secretsoutbound).

## API processes

The API image runs several uvicorn processes in one container.

`EAP_API_WORKERS` sets how many (1 to 32). Unset, it is one per whole CPU of the container's CPU limit (at least 1,
at most 4; the Kubernetes manifest's limit of 2 gives 2); without a limit, 2 on a machine with two CPUs or more.
`scripts/dev-up.sh` runs one process.

A value outside that range stops the container at start. The entrypoint also sets `EAP_SERVER_STARTED_AT`, so that what
a start does once (the one-time setup code of the [built-in admin account](admin-account.md)) is not repeated by every
process. The startup reconcile of the built-in agents runs under a database lock, once at a time.

### Limits and caches with several processes

The processes share nothing in memory.

- Rate limits and concurrency caps (webhooks, external agents, OTLP, SSE streams, MCP calls in flight) are counted in
  the database with `EAP_RATE_LIMIT_BACKEND=shared`, so that all processes and replicas share one limit
  ([Expose Studio and the API](expose.md), "Limits with more than one API process"). The entrypoint sets `shared` when it
  starts more than one process and the variable is unset; `deploy/k8s/configmap.yaml` sets it too. With `memory`, N
  processes admit up to N times each value.
- `EAP_LOKI_MAX_QUERIES` and `EAP_KB_BINARY_UPLOAD_CONCURRENCY` are always per process: the pod admits N times the
  value, and upload memory is bounded at N times as well. Lower a value if the total matters.
- Refusal counters (`refusals_since_start` of a webhook trigger) are those of the process that answers.
- Short caches (model discovery, capability probes, scorer suggestions, ZITADEL user info) fill and expire per process.
  A change that clears one clears it only in the process that handled it; the others follow within the cache's time to
  live.

### Database connections

Every pool is explicit. Each pool also checks a connection before it hands it out (`pre_ping`). A value out of range
stops the process at start; the message names the variable.

| Pool (per process) | Variables | Default | Connects to |
| --- | --- | --- | --- |
| API requests | `EAP_API_DB_POOL_SIZE`, `EAP_API_DB_MAX_OVERFLOW`, `EAP_API_DB_POOL_TIMEOUT_SECONDS` | 5, 10, 30 | pooler, if set |
| API shared limits (`EAP_RATE_LIMIT_BACKEND=shared`) | `EAP_LIMITS_DB_POOL_SIZE`, `EAP_LIMITS_DB_MAX_OVERFLOW`, `EAP_LIMITS_DB_POOL_TIMEOUT_SECONDS` | 2, 3, 2 | Postgres |
| API `LISTEN` (run streams) | none: one connection | 1 | Postgres |
| API DBOS client (run hand-off) | `EAP_API_DBOS_POOL_SIZE` | 5, no overflow | Postgres |
| Worker runs and steps | `EAP_WORKER_DB_POOL_SIZE`, `EAP_WORKER_DB_MAX_OVERFLOW`, `EAP_WORKER_DB_POOL_TIMEOUT_SECONDS` | 5, 10, 30 | pooler, if set |
| Worker DBOS system database | `EAP_DBOS_SYS_POOL_SIZE` | 20, no overflow, and 1 for `LISTEN` | Postgres |
| Worker heartbeat and takeover | none: fixed | 2 | Postgres |
| Worker schedule tick (DBOS database) | `EAP_SCHEDULE_TICK_DB_POOL_SIZE`, `EAP_SCHEDULE_TICK_DB_MAX_OVERFLOW`, `EAP_SCHEDULE_TICK_DB_POOL_TIMEOUT_SECONDS` | 2, 2, 30 | Postgres |
| Worker DBOS client (source sync) | `EAP_WORKER_DBOS_CLIENT_POOL_SIZE` | 5, no overflow | Postgres |

DBOS fixes its own pools' checkout timeout at 30 s.

`EAP_DATABASE_POOLER` (`host:port`) sends the two pools marked "pooler" to PgBouncer in transaction mode, with the
credentials and database name of `EAP_DATABASE_URL` and without server-side prepared statements. Everything else
connects to the address in `EAP_DATABASE_URL` and `EAP_DBOS_URL`, and so do migrations and command-line tools.
Unset (the Compose quick start and the development stack), every pool connects to Postgres.

In transaction mode a client gets a server connection for one transaction at a time. `LISTEN`, session-level `SET`,
DBOS's system database and migrations therefore stay on direct connections, and code on a pooled engine keeps every
setting and lock inside one transaction (`SET LOCAL`, `pg_advisory_xact_lock`).
`deploy/k8s` sets it (`deploy/k8s/pgbouncer.yaml`).

### Connection budget

What the Kubernetes deployment can open against Postgres `max_connections` (300 in `deploy/k8s/postgres.yaml`, 3 of
them reserved for superusers), with every pool full:

| Consumer | Connections | How it adds up |
| --- | --- | --- |
| PgBouncer | 70 | `default_pool_size` 60, `reserve_pool_size` 10, `max_db_connections` 70 (`deploy/k8s/pgbouncer-start.sh`) |
| One API pod (`EAP_API_WORKERS=2`) | 22 direct | per process: limits 5, `LISTEN` 1, DBOS client 5 |
| One worker pod | 32 direct | DBOS 20 + 1, heartbeat 2, schedule tick 4, DBOS client 5 |
| OpenFGA | 30 | `OPENFGA_DATASTORE_MAX_OPEN_CONNS`; a rolling restart briefly doubles it |
| ZITADEL | 10 | `ZITADEL_DATABASE_POSTGRES_MAXOPENCONNS`; one pod, replaced, never doubled |
| Migrations | 2 | one connection for Alembic, one for the plug-in branches (the workers are down; the API too when a deploy drains) |
| Backups | 2 | `pg_dump`, one database at a time, and its readiness check |
| Operator and `up.sh` (`psql`) | 10 | reserve |

| Replicas (API, worker) | Total of 297 |
| --- | --- |
| 1, 1 (what `up.sh` runs) | 178 |
| 2, 2 | 232 |
| 3, 3 | 286 |
| 6, 1 | 288 |

The total is 124 + 22 for each API pod + 32 for each worker pod. A deploy that keeps the API up rolls it over one
extra pod at a time (22 more for about a minute, while the migration's 2 are already free again), so leave that much
room: 3 API and 3 worker pods do not. Older worker versions count as worker pods: after an incompatible release one
pod per older version keeps running until its runs end (at most 2 by default, `PYDANTICOS_MAX_OLD_VERSIONS`). Beyond the table, raise `max_connections` (and the memory of Postgres) or lower
pool sizes first.

On the other side of PgBouncer, an API pod opens up to 30 client connections and a worker pod up to 15
(`max_client_conn` 600). With one replica of each that is 45, under the 60 server connections, so nothing waits. With
more, transactions queue for a server connection; a query that has waited 30 s fails (`query_wait_timeout`, the same
bound as a pool checkout). Some work holds a transaction open while it needs a second connection (the locks of webhook
starts, member writes and the startup reconcile): at most 9 per API process, so keep the server pool well above 9 times
the number of API processes.

Without the pooler the pools marked "pooler" count too: 52 for an API pod of 2 processes and 47 for a worker pod.
