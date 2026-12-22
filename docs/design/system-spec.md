# System Specification

> Version: 2026-12-13 · Checked against release 0.8.0, commit `9c59f74e` · 繁體中文版：[system-spec.zh-TW.md](./system-spec.zh-TW.md)

## Purpose, scope and audience

This document specifies the functional and non-functional requirements of Durable. It is the basis for development, testing and acceptance. Durable is a self-hostable platform for building, running and observing AI agents and their workflows. Every run is a durable record in the database. If a process stops, the run record is kept, and the run continues or ends with a status that says why. An external action whose result the stop left unknown is not sent again (NFR-2 states the limits).

The scope is what the code of the release named above does: agents and versions, runs and conversations, tools and MCP, workflows and approvals, knowledge bases and memory, guardrails, evaluation, schedules and webhooks, access by other programs, secrets and connected accounts, the Architect and agents that work with agents, observability, the Studio interface, identity and multi-tenancy. A requirement without a label is implemented. What the code does not have is listed once, under "Planned", at the end.

Audience: platform engineers (implementation and acceptance), product and project owners (scope confirmation), and adopting teams (what the system can and cannot do). Architecture decisions and their reasons are in the [Architecture Design](./architecture.md). The development method is in [AI-Assisted Development](./ai-assisted-development.md).

## Terms and roles

| Term | Definition |
| --- | --- |
| Tenant | The outermost isolation unit for data and permissions. Every query is filtered by the caller's tenant. An id from another tenant returns 404. |
| Agent | A declarative specification: instructions, model, tools, processors, knowledge bases, memory, output, approval and limit settings. It has a draft and immutable published versions. |
| Version | An immutable snapshot of an agent or workflow after publishing. Versions can be compared and restored. A run is bound to one version or to a draft snapshot. |
| Run | The execution record of one agent, tool, conversation turn, workflow, evaluation or background job. One run corresponds to one durable workflow with the same id. |
| Event | A record written to a run in sequence order (`seq`): model request, tool call, step, terminal state and so on. Each event has a unique `event_key`. A replay returns the existing row. |
| Step | The smallest replayable unit recorded by the durable execution engine. Once its output is written, it is not executed again on replay. A step cut off before that is executed again. |
| Side effect | A call that changes something in an external system. It is recorded in three stages, "reserve, call, complete". If the process stops before the result is recorded, the call is not repeated, unless the tool is declared idempotent (NFR-2). |
| Tool | A function an agent or a workflow can call: a built-in platform tool, a tool of an MCP server, or another published agent or workflow. |
| MCP server | An external tool server of a tenant (Streamable HTTP): registered by URL, or installed from the catalog and run by the platform. |
| Workflow | A declarative flow graph of typed steps. Branch and loop conditions are data comparisons, not code. |
| Approval | A wait for a person to decide: a workflow step, or a gated tool call of an agent. Of approve, reject and timeout, only one takes effect. |
| Knowledge base | A collection of documents of a tenant. The documents are extracted, chunked and embedded for retrieval. Retrieval results carry citations. |
| Memory | Information kept across turns: working memory, observational memory, semantic recall, and shared memory stores that several agents use. |
| Conversation | A series of agent runs with history. A conversation allows one active turn at a time. |
| Processor | A declarative guardrail attached to an agent: PII redaction, regular-expression blocklist, length limit, content moderation. |
| Secret | A named credential of a tenant, stored encrypted and referred to as `secret:<name>`. |
| Architect | The built-in agent that turns a plain-language request into an agent or a workflow. |
| Studio | The web interface (Next.js). |
| Control plane (API) | The FastAPI service: authentication, authorization, run recording, queueing, event streaming. It runs no agent logic. |
| Worker | The process that hosts the durable execution engine and the agent runtime. It takes runs from the queues and persists them step by step. |

Roles of a tenant: **admin**, **editor** and **viewer**. The roles are enforced with the OpenFGA policy (FR-11.5). A person who decides an approval is an **approver**: a relation that can be granted on one agent or workflow. An **end user** talks to agents through conversations or another front end. An **external program** uses the API with a key.

## Functional requirements

Each requirement names its API, module or setting. API paths are relative to `/api/v1`, except `/healthz` and paths under `/.well-known`.

### FR-1 Agents and versions

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-1.1 | Create, list, read and update an agent draft | `POST/GET /agents`, `GET/PATCH /agents/{id}` |
| FR-1.2 | Publish as an immutable version. Publishing checks the model allow list, the referenced tools, MCP servers, knowledge bases and memory stores, RE2 patterns and prompt placeholders | `POST /agents/{id}/versions` |
| FR-1.3 | Compare any two versions. Restore an old version as a new version that records its source | `GET /agents/{id}/versions/compare`, `POST /agents/{id}/versions/{n}/restore` |
| FR-1.4 | List the allowed models. A run can ask for a model override, model settings, a version or the draft | `GET /models`, `runs.draft_spec` |
| FR-1.5 | An agent declares request-context fields. A run validates the context sent by the client. `tenant_id`, `user_id` and `run_id` are reserved and are not accepted from the client | `GET /agents/{id}/request-context`, `POST /agents/{id}/request-context/validate` |
| FR-1.6 | An agent can declare the JSON Schema of its answer, tool calls that need approval, per-run limits (requests, tool calls, tokens, cost) and up to three fallback models | `AgentSpec.output`, `approvals`, `limits`, `fallback_models` |
| FR-1.7 | Archive and unarchive an agent | `POST /agents/{id}/archive`, `POST /agents/{id}/unarchive` |
| FR-1.8 | Definition resources (agents, workflows, schedules, evaluation suites and cases, scorers, source connections, sources, MCP servers, memory stores) carry a revision. A write with a stale `If-Match` returns 412 and writes nothing. A write without `If-Match` is accepted unless `EAP_REQUIRE_IF_MATCH` is on (off by default) | `ETag` / `If-Match`, `eap_api.concurrency` |

### FR-2 Runs and event streaming

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-2.1 | Start an agent run. The caller supplies a `run_id` for an idempotent retry. Creation returns 201; the same `run_id` and input again returns 200 with the recorded run; the same `run_id` with other input returns 409 | `POST /agents/{id}/runs` |
| FR-2.2 | List and read runs. Stored statuses: `queued`, `running`, `completed`, `skipped`, `failed`, `needs_attention`. A running run is shown as `recovering`, `waiting_approval` or `sleeping` when that applies | `GET /runs`, `GET /runs/{id}` |
| FR-2.3 | Replay the durable event log. Event `seq` is continuous with no gaps, and `event_key` is unique | `GET /runs/{id}/events?after_seq=` |
| FR-2.4 | Live SSE streaming: replay the events after `Last-Event-ID` or `after_seq`, then send live events and token deltas. A heartbeat every 10 seconds. A non-integer `Last-Event-ID` returns 400 | `GET /runs/{id}/stream` |
| FR-2.5 | Record the tokens and priced cost of each model request, in the same transaction as the event. The run row carries the totals. A model without a price is recorded without a cost | `run_model_requests`, `config/model-prices.json` |
| FR-2.6 | Each run provides a span tree with tokens and cost, built from the durable events | `GET /runs/{id}/trace` |
| FR-2.7 | A tool can be test-run on its own, under the same allow list and side-effect rules | `POST /tools/{id}/runs`, `eap.tool_run` |
| FR-2.8 | Cancel a run and its child runs. The interface specification states what is refused and how a side effect of unknown outcome ends | `POST /runs/{id}/cancel` |
| FR-2.9 | Attach files to a chat message: images, PDF, plain text, Markdown, CSV and JSON, up to 5 per message and 10 MiB each (default). The bytes are kept in file or S3-compatible storage, not in the database | `POST /attachments`, `EAP_CHAT_ATTACHMENT_MAX_BYTES`, `EAP_BLOB_BACKEND` |
| FR-2.10 | Give feedback on a message or a trace | `PUT /conversations/{id}/messages/{message_id}/feedback`, `POST /traces/{id}/feedback` |

### FR-3 Conversations

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-3.1 | Create, list, read, update and delete conversations. A conversation is bound to one agent and one resource (user) | `/conversations`, `POST /agents/{id}/conversations` |
| FR-3.2 | Start a turn in a conversation. A conversation has one active turn at a time, enforced under the conversation row lock | `POST /conversations/{id}/runs` |
| FR-3.3 | History trimming: the last 20 turns by default (1–200), with an optional token limit. The total history is capped at 1,000,000 bytes by default | `HistoryConfig`, `EAP_MAX_HISTORY_BYTES` |
| FR-3.4 | Copy a conversation | `POST /conversations/{id}/clone` |

### FR-4 Tools and MCP

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-4.1 | List the tool catalog: the built-in tools and the MCP tools in use by agents. `EAP_ALLOWED_TOOLS`, when set, limits which tools agents and workflows may use | `GET /tools` |
| FR-4.2 | The Worker adds platform tools that the agent does not list: `retrieve` when a knowledge base is attached, `update_working_memory` when there is writable working memory, and memory tools when a shared store is attached. These names are reserved | `eap_worker.platform_tools`, `memory.py`, `shared_memory.py` |
| FR-4.3 | Register MCP servers (Streamable HTTP): create, list, read, update, delete, test. Header secrets are encrypted with AES-GCM, support key rotation and are never returned | `/mcp-servers`, `EAP_SECRETS_KEY`, `EAP_SECRETS_OLD_KEYS` |
| FR-4.4 | An agent run can call the tools of registered servers. A call times out after 60 seconds by default | `eap_worker.mcp`, `EAP_MCP_TIMEOUT_SECONDS` |
| FR-4.5 | Browse a catalog of MCP servers and add one. A package entry runs as a managed server, which needs Kubernetes; a remote entry is registered by URL | `GET /mcp-catalog`, `POST /mcp-servers/from-catalog` |
| FR-4.6 | A managed server can be started, stopped and restarted, and shows its state and logs. It stops after 30 idle minutes by default, unless it is set to stay warm | `/mcp-servers/{id}/runtime`, `EAP_MCP_IDLE_MINUTES` |
| FR-4.7 | Every tool call passes one guarded path: grants are checked, `secret:<name>` references are resolved at the call, a side effect is reserved, and resolved values are redacted from results and errors. A reference chosen by a model resolves only after a person approves the call | `eap_worker.guarded_call` |
| FR-4.8 | `http.request` calls external HTTPS services, with a URL or through a connection (FR-14.6). A second tool, `http.request_unsafe`, exists only for hosts the operator lists (none by default) | `eap_worker.http_tool`, `EAP_HTTP_UNSAFE_ALLOW_HOSTS` |

### FR-5 Workflows and approvals

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-5.1 | Create, list, read and update a workflow draft, and publish it as a version | `/workflows`, `POST /workflows/{id}/versions` |
| FR-5.2 | Step kinds: `agent`, `tool`, `mcp_tool`, `workflow`, `branch`, `parallel`, `approval`, `input`, `foreach`, `loop`, `evaluate`, `sleep`. Conditions are data comparisons, not code | `eap_schemas.workflows` |
| FR-5.3 | Start a workflow run. An agent step runs as a child run. A parallel branch and a loop iteration run as child workflows | `POST /workflows/{id}/runs`, `eap.workflow_run`, `eap.workflow_branch`, `eap.workflow_iteration` |
| FR-5.4 | Approval step: approve, reject and timeout compete for the same key, and exactly one takes effect. The decision event is written under the run row lock. The author chooses what a timeout does | `POST /workflows/runs/{run_id}/steps/{step_id}/approve`, `.../reject` |
| FR-5.5 | Limits, by default: 50 steps and 64 KiB per definition, 32 KiB per step output, 1 MiB flow context, 14 days per run, 100 iterations per loop, 2,000 step executions per run | `EAP_WORKFLOW_MAX_*` |
| FR-5.6 | A `workflow` step runs another published workflow as a child run, with the latest or a pinned version | `eap_schemas.workflows.SubWorkflowStep` |
| FR-5.7 | `foreach` runs its body once per list item, up to 8 at a time. `loop` repeats its body under a condition. Both need an explicit bound. `evaluate` scores a value inside the flow | `ForeachStep`, `LoopStep`, `EvaluateStep` |
| FR-5.8 | A `sleep` step waits durably for a duration or until a time | `SleepStep` |
| FR-5.9 | An `input` step waits for a person to submit data that fits a JSON Schema | `InputStep`, `POST /workflows/runs/{run_id}/steps/{step_id}/resume` |
| FR-5.10 | An `mcp_tool` step calls one MCP tool with fixed arguments, without a model. Publishing pins the tool's schema, and a changed tool is refused at run time | `McpToolStep`, `eap_worker.workflow_mcp` |
| FR-5.11 | A run can pause after each step and be resumed, and a run can be started as a repeat of an earlier run | `pause_after_each_step`, `rerun_of` |
| FR-5.12 | A publish can also publish the unpublished agents of the workflow, in one transaction. Without that option the publish is refused and names them | `GET /workflows/{id}/publish-check`, `publish_agents` |
| FR-5.13 | List, read, compare and restore workflow versions; archive and unarchive a workflow | `/workflows/{id}/versions`, `POST /workflows/{id}/versions/{n}/restore`, `POST /workflows/{id}/archive` |
| FR-5.14 | Built-in templates create drafts of agents, a workflow and an evaluation suite. Nothing is published or scheduled | `GET /workflow-templates`, `POST /workflow-templates/{id}/use` |
| FR-5.15 | Import an n8n workflow or a Dify app as drafts, with a preview and a report of what was not converted. A step that continues on error but writes to an outside system is reported (`lost_write_stops_run`), because a lost answer stops the run there | `POST /workflow-imports/preview`, `POST /workflow-imports` |
| FR-5.16 | Ask a model to explain a published workflow version in plain language | `/workflows/{id}/explanation` |
| FR-5.17 | List pending approvals in one inbox. A gated tool call of an agent waits there too, for 24 hours by default; on timeout it counts as denied | `GET /approvals`, `POST /runs/{id}/tool-approvals/{tool_call_id}/approve`, `.../deny` |

### FR-6 Knowledge bases

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-6.1 | Create, list, read (with embedding spend), update and delete knowledge bases. List the allowed embedding models | `/knowledge-bases`, `GET /embedding-models` |
| FR-6.2 | Upload, read, delete and re-ingest a document: Markdown, HTML, plain text, reStructuredText, PDF, YAML, JSON and source code. Default limits: 5 MiB per text document, 2 MiB for YAML and JSON, 25 MiB for PDF, and 2,000,000 tokens per ingest | `PUT /knowledge-bases/{id}/documents/{key}`, `GET /knowledge-upload-limits`, `EAP_KB_MAX_*` |
| FR-6.3 | Ingest is a durable workflow: embedding batches are persisted one by one, and after an interruption ingest continues from the unfinished batch. Two ingests at a time per Worker by default | `eap.kb_ingest`, `EAP_KB_INGEST_CONCURRENCY` |
| FR-6.4 | Rebuild the index as a new generation, abandon a pending generation, and extract documents again | `POST/DELETE /knowledge-bases/{id}/reindex`, `POST /knowledge-bases/{id}/reextract` |
| FR-6.5 | Search by pgvector cosine distance with an HNSW index, with an exact search for small scopes when the index returns too few rows. An agent retrieves through `retrieve`. Results are capped at 24 KiB, and citation numbers are continuous across the run | `POST /knowledge-bases/{id}/search`, `kb_chunks` |
| FR-6.6 | Keep a knowledge base in step with an outside source through a connection and a source. Source adapters are plug-ins; a GitHub repository adapter is included. A sync is a resumable durable workflow | `/settings/connections`, `/knowledge-bases/{id}/sources`, `eap.kb_source_sync` |
| FR-6.7 | Index the images of PDF documents and return them in search results. Off by default, per knowledge base, and needs an embedding model that takes images | `chunking.extract.pdf_images`, `EAP_IMAGE_EMBEDDING_MODELS` |
| FR-6.8 | A document keeps its original in the database. A move command or the workflow step `kb.originals.move` moves originals to the blob store, checks each one by size and SHA-256 before it clears the database copy, and leaves search unchanged. Blobs no document names are deleted after a retention period | [Document originals](../knowledge/originals.md), `kb.originals.move`, `EAP_KB_ORIGINAL_RETENTION_DAYS` |

### FR-7 Memory

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-7.1 | Working memory, per resource (default) or per conversation. Template mode (Markdown note ≤ 16 KiB) or schema mode (JSON, depth 3, 50 properties). It can be read-only. A write happens once, also on replay | `working_memories`, `/conversations/{id}/memory/working` |
| FR-7.2 | Observational memory: after a turn ends, a child workflow writes observations and reflections, one at a time per conversation | `eap.memory_observe_run`, `memory_observations` |
| FR-7.3 | Semantic recall: before a turn, retrieve past messages (`top_k` 4, at most 10), within a time limit; results ≤ 8 KiB. After a turn, new messages are embedded | `message_embeddings`, `eap.memory_recall`, `eap.memory_index` |
| FR-7.4 | Forgetting: delete the observations of a conversation, or the memory of one user in one agent or in the whole tenant | `DELETE /agents/{id}/memory/resources/{rid}`, `DELETE /memory/resources/{rid}` |
| FR-7.5 | Retention sweep of memory, daily at 03:00 UTC, with days set per category. The cutoff follows the schedule time, so the decision is the same after recovery. Off by default | `eap.memory_retention`, `EAP_MEMORY_RETENTION_*` |
| FR-7.6 | Shared memory stores: append-only records of at most 4 KiB, each with provenance that the model cannot set. A record can be superseded or forgotten. An agent uses at most 5 stores, read-only or read-write | `/memory-stores`, `memory_records`, `AgentSpec.memory.shared` |
| FR-7.7 | An external program can recall and read shared memory over MCP, and cannot write it | `memory.recall`, `memory.record.get` on `POST /mcp` |

### FR-8 Processors (guardrails)

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-8.1 | An agent can attach up to 8 processors in each of four phases: input, step, stream and output. The actions are allow, redact, block and truncate | `eap_schemas.processors` |
| FR-8.2 | Kinds: `pii_redact` (email, phone, credit card, IBAN, IPv4, US SSN), `regex_blocklist` (≤ 20 patterns of ≤ 200 characters, RE2), `max_length` (≤ 1,000,000 characters), `moderation` (an allowed model; it can only block) | `eap_processors` |
| FR-8.3 | List the processor catalog and configuration schema, test a processor, and query processing results. The matched text is not stored | `GET /processors`, `POST /processors/test`, `GET /processor-results` |

### FR-9 Observability

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-9.1 | Metrics: summary, time series and breakdown of run count, tokens, cost and latency, including retrieval and memory | `GET /metrics/summary`, `/metrics/timeseries`, `/metrics/breakdown` |
| FR-9.2 | Log search over Loki, restricted to the caller's tenant. It needs a Loki server | `GET /logs`, `EAP_LOKI_URL` |
| FR-9.3 | One OpenTelemetry trace per run, from the API request to each tool call, redacted before export. Export is off until an endpoint is set | `eap_observability`, `OTEL_EXPORTER_OTLP_ENDPOINT` |
| FR-9.4 | Accept OpenTelemetry traces of programs outside the platform over OTLP/HTTP, with a key of scope `otlp`, up to 4 MiB and 1,000 spans per request | `POST /otlp/v1/traces` |
| FR-9.5 | Studio lists traces and spans, including external ones | `GET /traces`, `GET /traces/{id}`, `GET /spans` |
| FR-9.6 | Each mutating API or MCP control call by an authenticated caller leaves an audit row without request bodies or credentials. Ingest, chat and webhook traffic keep their own records. Admins read the log. Rows are kept 400 days by default | `GET /audit`, `audit_log`, `EAP_AUDIT_RETENTION_DAYS` |

### FR-10 Studio

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-10.1 | Studio has a page for each area of this document: `/agents` (the home page), `/agents/new`, `/agents/{id}/chat`, `/agents/{id}/editor`, `/agents/{id}/memory`, `/agents/{id}/traces`, `/agents/{id}/tests`, `/agents/{id}/access`, `/architect`, `/workflows`, `/workflows/templates`, `/workflows/import`, `/workflows/schedules`, `/workflows/{id}`, `/workflows/{id}/runs/{runId}`, `/tools`, `/mcp`, `/processors`, `/knowledge`, `/memory`, `/webhooks`, `/external-access`, `/approvals`, `/test-suites`, `/scorers`, `/experiments`, `/metrics`, `/threads`, `/traces`, `/logs`, `/settings` | `apps/studio/src/app` |
| FR-10.2 | Old links (`/playground`, `/runs/{id}`, `/traces/{runId}`, `/datasets`) redirect to the current pages | `apps/studio/src/app` |
| FR-10.3 | With a policy that can explain permissions, Studio hides the controls the caller cannot use and says what is missing when a request is refused | `GET /iam/explain` |

### FR-11 Multi-tenancy and authentication

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-11.1 | All data and queries are isolated by tenant. Child rows are bound to the tenant by composite foreign keys. An id from another tenant returns 404 | All stores |
| FR-11.2 | Authentication is done by identity plug-ins. `EAP_AUTH_MODE` is `dev` or `production` (`api_key` is a deprecated alias). Unset or unknown values stop startup. The development bearer works only in `dev` and only from the loopback address | `eap_iam`, `plugins/iam-*`, `EAP_IAM_IDENTITY` |
| FR-11.3 | People can sign in through an identity provider. The `zitadel` plug-in verifies its access tokens. Studio signs in with OIDC code and PKCE, to ZITADEL or to another OpenID Connect provider whose tokens an installed plug-in accepts. Multi-factor sign-in and password reset are the provider's | `plugins/iam-zitadel`, `EAP_STUDIO_AUTH` |
| FR-11.4 | A signed-in caller belongs to one tenant. With ZITADEL, a configured map turns an organisation into a tenant, and an organisation outside the map is refused with 403 | `EAP_ZITADEL_ORG_TENANT_MAP` |
| FR-11.5 | Tenant roles: admin, editor, viewer. The OpenFGA policy enforces them on reads, writes and approvals. **Off by default:** the default policy `openaccess` treats every signed-in user as an admin, and `production` refuses it unless `EAP_IAM_ALLOW_TRANSITIONAL=1` | `plugins/iam-openfga`, `EAP_IAM_POLICY` |
| FR-11.6 | Programs use API keys. A key belongs to a tenant and carries scopes, optional allow lists of agents, workflows and memory stores, and optional allowed origins. A tenant key can be listed and revoked | `/api-keys` |
| FR-11.7 | **Partly implemented.** Implemented: removing a member through the members API ends that member's connected accounts, and memory is forgotten through the forgetting API. Not implemented: forgetting memory and resources automatically when a user is disabled or deleted | `/iam/members/{id}`, `DELETE /memory/resources/{rid}` |
| FR-11.8 | With OpenFGA, one agent, workflow, knowledge base, memory store, secret or MCP server can be granted to a member or a role. The resource and its link to the tenant are kept in step through a transactional outbox. A check that cannot be answered denies | `/iam/access/{kind}/{id}`, `authz_link_outbox` |
| FR-11.9 | Without an identity provider, one built-in admin account signs in with a password. Setup needs a one-time code. The password has at least 12 characters, is stored as an argon2id hash, and repeated failures are throttled | `plugins/iam-localadmin`, `/auth/local` |
| FR-11.10 | A person can create, list and revoke their own API keys, which expire after 90 days by default and at most 365 | `/iam/me/api-keys` |
| FR-11.11 | With OpenFGA, an agent or workflow uses a secret, an MCP server or a connection only when it was granted it | `EAP_AGENT_GRANTS_ENFORCE`, `/agents/{id}/grants`, `/workflows/{id}/grants` |
| FR-11.12 | With ZITADEL, an admin lists, invites, changes and removes members. The last admin cannot be removed or demoted | `/iam/members` |

### FR-12 Schedules and inbound webhooks

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-12.1 | A schedule starts the latest published version of a workflow on a five-field cron expression in a time zone, with a fixed input. A missed window fires once. One fire starts at most one run | `/workflows/{id}/schedules`, `/workflows/schedules/{id}`, `EAP_SCHEDULE_TICK` |
| FR-12.2 | An inbound webhook starts a workflow run after its HMAC signature is verified (GitHub, Standard Webhooks or a custom format). The payload is validated and mapped to the input; it cannot choose the workflow, tenant or secret. **Off by default** | `POST /hooks/{trigger_id}`, `EAP_WEBHOOKS_ENABLED` |
| FR-12.3 | A new trigger is disabled. Only a signed-in person with the right on its secrets enables it. A change to what it grants disables it again | `/webhook-triggers`, `POST /webhook-triggers/{id}/enable` |
| FR-12.4 | A repeated delivery does not start a second run. Triggers have rate, concurrency, daily and body-size limits, and deliveries can be listed | `GET /webhook-deliveries` |

### FR-13 Access by other programs

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-13.1 | An MCP client can read, draft, publish, run and diagnose a tenant's platform with a tenant key. Reading needs scope `mcp`, changing needs `manage`; publishing and deciding approvals need their own scopes (`publish`, `approvals:own`) | `POST /mcp`, `eap_api.mcp_control` |
| FR-13.2 | An MCP client can sign in with OAuth (PKCE) after a person approves it. It can read, and can ask the Architect for changes. **Off by default** | `/mcp-oauth`, `EAP_MCP_OAUTH_ENABLED` |
| FR-13.3 | Every published agent and workflow can be used over AG-UI: run, reattach, read the thread, answer approvals, attach files, and add messages without a run | `/ag-ui/agents/{id}`, `/ag-ui/workflows/{id}` |
| FR-13.4 | An external agent can run only the workflows an admin exported and enabled, over MCP or A2A 1.0, with a `run` key that expires. It cannot approve or answer anything. **Off by default** | `/external/mcp`, `/external/a2a/{endpoint_id}/rpc`, `/agent-access`, `EAP_EXTERNAL_ACCESS_ENABLED` |
| FR-13.5 | An external start has an idempotency key, quotas, rate limits and a deadline, and a client sees only its own runs | `eap_api.services.external_runs`, `EAP_EXTERNAL_*` |

### FR-14 Secrets and connected accounts

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-14.1 | Store, replace, tag, list and delete tenant secrets, and see where one is used. Values are encrypted and never returned. A secret in use by a managed MCP server or a webhook trigger cannot be deleted | `/secrets`, `GET /secrets/{name}/usages` |
| FR-14.2 | A credential can be entered in a masked input, also on an approval card that an agent requests | `secrets.request` |
| FR-14.3 | A person connects, checks and disconnects their own account at an app an admin added (Gmail, Google Calendar, Google Drive). The access is stored sealed. It needs the settings for OAuth to be set. Agents cannot use it yet (see "Planned"), and until they can, Studio does not show these settings; the API stays | `/apps`, `/me/connections`, `/oauth/callback` |
| FR-14.4 | An agent names the stored secrets it passes to tools. Publishing grants them; naming a secret only in the instructions gives no access. A draft and its publish card warn about a missing or undeclared secret | `AgentSpec.secrets`, [Secrets](../secrets.md) |
| FR-14.5 | The values of the secrets a run has used are masked in every later tool result and error of that run, of its workflow and of the runs it starts. Images are not masked | [Guarded tool calls](../tools/guarded-tool-calls.md) |
| FR-14.6 | A connection is a named way to reach an outside service: GitHub, or any HTTP API with a key in a header or a query parameter, a user name and password, or no sign-in. It keeps the name of a stored secret, never its value, and sends the credential only to its allowed hosts. It can be tested before it is saved. A secret a connection uses cannot be deleted. Publishing a workflow or agent that names a connection grants it; managing connections needs an admin | `/settings/connections`, [Connections](../connections.md) |

### FR-15 The Architect and agents that work with agents

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-15.1 | The Architect drafts agents and workflows from a description. Saving a draft needs no approval; publishing, restoring, archiving, schedule changes and MCP server changes wait for a person | `/architect`, `eap_worker.architect_tools` |
| FR-15.2 | The Architect works with the caller's rights: for a viewer it only reads | `eap_api.services.converse`, `eap_worker.read_only` |
| FR-15.3 | An agent can call other published agents and workflows as tools. A call is a child run, waited for or in the background | `agent_tools`, `workflow_tools` |
| FR-15.4 | A parent run can send messages to a background child, and a child can ask its parent; a person answers when the parent cannot | `agent_links`, `agent_messages` |
| FR-15.5 | A run subscription starts an agent turn when a run of a workflow or schedule finishes, within a rate and depth limit | `/run-subscriptions`, `EAP_RUN_SUBSCRIPTION_MAX_PER_HOUR` |
| FR-15.6 | An agent with `workflows.manage` can write, change and activate workflows under its supervision settings | `AgentSpec.supervision`, `eap_worker.workflow_management` |
| FR-15.7 | An agent with `operations.propose` can ask for a change. The platform writes a card that says what would happen, and the change is made only when a person approves it, with that person's rights | `eap_api.services.operations`, `operation_proposals` |

### FR-16 Evaluation

| ID | Requirement | Basis |
| --- | --- | --- |
| FR-16.1 | Manage test suites and cases for an agent or a workflow, and import and export a suite | `/agents/{id}/eval-suites`, `/workflows/{id}/evals/suites`, `/eval-suites` |
| FR-16.2 | Start an evaluation run, read per-case results and compare runs. A run can repeat each case up to 10 times (trials) and then reports the flaky cases and a 95% range of the pass rate. Evaluators: equals, contains, regex, JSON schema, field equals, maximum duration, maximum cost and LLM judge | `/agents/{id}/evals/runs`, `/workflows/{id}/evals/runs`, `GET /agents/{id}/evals/compare` |
| FR-16.3 | Attach reusable scorers to an agent to score finished runs at a sampling rate, or score one run on demand. LLM judge calls have a daily budget per tenant | `/scorers`, `POST /runs/{id}/score`, `EAP_SCORING_JUDGE_DAILY_CALLS` |
| FR-16.4 | Ask a model to suggest scoring rules for an agent or workflow | `/agents/{id}/scorer-suggestions`, `/workflows/{id}/scorer-suggestions` |

## Non-functional requirements

| ID | Requirement | Verification |
| --- | --- | --- |
| NFR-1 Durability | Every run is one DBOS workflow whose id equals the run id. After a Worker is stopped by `kill -9` at any step, a Worker with the same executor id finishes the run, and another Worker of the same version takes over when an executor stays silent (180 seconds by default). Recorded steps are not executed again; a step with no recorded output is. A run recorded but not handed to the queue is started later by a sweep | `tests/recovery` crash matrix; `eap_worker.executor_takeover`, `stranded_runs` |
| NFR-2 Side effects after a crash | An external side effect is reserved under `run_id:tool_call_id`. If the process stops between the call and the completion, the run ends in `needs_attention` and is not called again automatically. A tool declared idempotent may be called again with the same key, and a read-only call is repeated. When a call that changes something may have been sent and its answer is lost (an `http.request` with any method but `GET`, or an MCP tool that changes something), the run ends in `needs_attention` too and the call is not sent again. A request that was certainly not sent and a failed `GET` are ordinary error results. A run that waits for a child run that ended this way ends in `needs_attention` as well | A fake external service deduplicates by idempotency key and counts calls. Scenarios assert the expected number of effects and calls |
| NFR-3 Event integrity | `seq` is assigned under the row lock, continuous with no duplicates. An append on replay returns the existing row. SSE replay matches the database | Crash matrix assertions; API suite |
| NFR-4 Deterministic replay | The clock, version resolution, environment limits and approval deadlines are read once inside a recorded step. Exceptions inside a step can be pickled, and on replay their type and message are unchanged | Worker suite |
| NFR-5 Tenant isolation | A cross-tenant read returns 404. Log search does not cross tenants. Reserved context fields are not accepted from the client | Cross-tenant scenarios in the API suite |
| NFR-6 Input guard | A request body over its route's limit returns 413. The default for JSON writes is 256 KiB; upload and ingest routes have their own limits (FR-2.9, FR-6.2, FR-9.4). Non-strict UTF-8 or NUL returns 415. JSON depth over 32 or an unstorable string returns 422, with at most 20 errors and no input echoed. 401 comes before 422 | `eap_api.request_guard` tests |
| NFR-7 Outbound policy | Traffic to MCP servers uses https only. Private, loopback, link-local and metadata addresses are rejected. DNS is checked again at connect time. Redirects are not followed. Responses are capped at 1 MiB. Exceptions exist only for hosts the operator lists (none by default) | `eap_secrets` suite, `tests/recovery/test_mcp_safety.py` |
| NFR-8 Secrets | Secret values and MCP header values are encrypted with AES-GCM, can be rotated from old keys and are never returned. Tool results, errors, logs and spans mask echoed secrets. A malformed key stops startup | `eap_secrets` suite |
| NFR-9 Model governance | The model and embedding-model allow lists are checked at publish, at run start and before every call. Tests use scripted `test:*` models and call no real model | `EAP_ALLOWED_MODELS`, `EAP_ALLOWED_EMBEDDING_MODELS` |
| NFR-10 Latency and capacity | Queue poll 1 second. Worker heartbeat 5 seconds; after 20 seconds without one a run is shown as recovering. SSE streams: 200 per API process and 10 per caller, lifetime 3600 seconds. 32 agent runs at once per Worker and 16 per tenant. Embedding batch 32 inputs or 16,384 tokens, timeout 120 seconds. These are defaults | Settings; API and Worker suites |
| NFR-11 Observability | Logs carry the tenant and run id. Usage and cost are written in the same transaction as events. Only `eap_observability` imports OpenTelemetry | import-linter; observability suite |
| NFR-12 Schema management | Alembic is the only schema owner, and every migration has a downgrade. The API and Worker refuse to start when the database is not at head; a Worker of an older release may be set to run on a newer schema. `alembic check` stays clean. A migration that removes or narrows something declares why | `packages/db/db_tests`, `EAP_WORKER_NEWER_SCHEMA` |
| NFR-13 Layer boundaries | The import-linter contracts in `pyproject.toml` hold. A violation fails the build. API entry points reach data only through services | `uv run lint-imports`, `test_architecture_app_state.py` |
| NFR-14 Accessibility (Studio) | Every main page has one `main` and one level-one heading and passes axe in light and dark themes. No horizontal scroll at 400 px. Keyboard operable. `prefers-reduced-motion` is honored. Lighthouse accessibility score ≥ 95 | Vitest a11y and frame tests; Lighthouse by hand |
| NFR-15 Licensing and branding | No code, names or logos of third-party products. Third-party packages are listed in `THIRD_PARTY_NOTICES.md` | Reviewer check; licence tests in `tests/deploy` |
| NFR-16 Changing workflow code | A change to what a durable workflow replays must be declared, and the build checks it | `eap_worker.layout --check` |
| NFR-17 Retention of execution history | The engine's workflow history can be deleted after a set number of days (off by default). Forgetting a user's memory also scrubs it from that history (on by default) | `EAP_DBOS_HISTORY_RETENTION_DAYS`, `EAP_FORGET_SCRUBS_WORKFLOW_HISTORY` |
| NFR-18 Local installation | `docker compose up` starts Postgres, the API, the Worker and Studio from a clean checkout; the first admin is created with a one-time link. Managed MCP servers are not available there | `compose.yaml`, `.github/workflows/compose.yml` |

## Interface specification

Routes are under `/api/v1`, with JSON requests and responses unless stated. `{id}` stands for the resource id. Reading another tenant's resource returns 404. The request guard runs before the route (see NFR-6).

| Resource | Endpoints | Description |
| --- | --- | --- |
| Agent | `POST/GET /agents`, `GET/PATCH /agents/{id}`, `POST /agents/{id}/archive`, `POST /agents/{id}/unarchive`, `GET /agents/{id}/secrets-used`, `GET /agents/{id}/publish-grants` | Draft and life cycle |
| Version | `POST/GET /agents/{id}/versions`, `GET /agents/{id}/versions/{n}`, `GET /agents/{id}/versions/compare`, `POST /agents/{id}/versions/{n}/restore`, `GET /definitions/{kind}/{id}/provenance` | Publish, compare, restore |
| Run options | `GET /models`, `GET /providers`, `POST /providers/{id}/test`, `GET /agents/{id}/request-context`, `POST /agents/{id}/request-context/validate` | Models and context fields |
| Run | `POST /agents/{id}/runs`, `GET /runs`, `GET /runs/histogram`, `GET /runs/{id}`, `GET /runs/{id}/events`, `GET /runs/{id}/stream`, `GET /runs/{id}/trace`, `GET /runs/{id}/children`, `GET /runs/{id}/messages`, `POST /runs/{id}/score`, `POST /runs/{id}/cancel` | Start returns 201, the same request again 200, the same `run_id` with other input 409. Cancel returns 202 and ends the run and its child runs as `failed` (`run_cancelled`); a run with a side effect still reserved ends `needs_attention`, because the outcome is unknown. A call already sent is not recalled. Once the cancel is recorded, no new call that changes something starts in the run or its child runs. An ingest run, a child agent, tool or eval run that its parent waits for, and a run that has already ended answer 409 |
| Conversation | `POST /agents/{id}/conversations`, `GET /conversations`, `GET/PATCH/DELETE /conversations/{id}`, `POST /conversations/{id}/runs`, `POST /conversations/{id}/clone`, `GET /conversations/{id}/feedback`, `PUT/DELETE /conversations/{id}/messages/{message_id}/feedback` | A turn goes through `eap.agent_run` |
| Attachment | `POST /attachments`, `GET/DELETE /attachments/{id}` | Chat files |
| Tool | `GET /tools`, `GET /tools/{id}`, `POST /tools/{id}/runs` | Single-tool test run |
| MCP server | `POST/GET /mcp-servers`, `GET/PATCH/DELETE /mcp-servers/{id}`, `POST /mcp-servers/{id}/test`, `POST /mcp-servers/from-catalog`, `GET /mcp-catalog`, `GET /mcp-catalog/{name}`, `GET /mcp-servers/{id}/runtime`, `GET /mcp-servers/{id}/runtime/logs`, `POST /mcp-servers/{id}/runtime/{action}`, `POST /mcp-servers/{id}/tools/{tool}/runs` | Secrets are not returned |
| Workflow | `POST/GET /workflows`, `GET/PATCH /workflows/{id}`, `POST/GET /workflows/{id}/versions`, `GET /workflows/{id}/versions/{n}`, `POST /workflows/{id}/versions/{n}/restore`, `POST /workflows/{id}/archive`, `POST /workflows/{id}/unarchive`, `GET /workflows/{id}/publish-check`, `GET/POST /workflows/{id}/explanation`, `GET /workflows/agent-output-schema` | |
| Workflow run | `POST /workflows/{id}/runs`, `POST /workflows/runs/{run_id}/steps/{step_id}/approve`, `POST /workflows/runs/{run_id}/steps/{step_id}/reject`, `POST /workflows/runs/{run_id}/steps/{step_id}/resume` | Decisions and input |
| Approval | `GET /approvals`, `GET /approvals/{run_id}/{kind}/{key}`, `POST /runs/{id}/tool-approvals/{tool_call_id}/approve`, `POST /runs/{id}/tool-approvals/{tool_call_id}/deny` | Inbox and agent tool decisions |
| Template and import | `GET /workflow-templates`, `GET /workflow-templates/{id}`, `POST /workflow-templates/{id}/use`, `POST /workflow-imports/preview`, `POST/GET /workflow-imports`, `GET /workflow-imports/{id}`, `GET/POST /workflows/{id}/import-resolution` | Drafts only |
| Schedule | `POST/GET /workflows/{id}/schedules`, `GET /workflows/schedules`, `GET/PATCH/DELETE /workflows/schedules/{id}` | |
| Webhook | `POST /hooks/{trigger_id}`, `POST/GET /webhook-triggers`, `GET/PATCH /webhook-triggers/{id}`, `POST /webhook-triggers/{id}/enable`, `POST /webhook-triggers/{id}/enable-request`, `POST /webhook-triggers/{id}/decision`, `POST /webhook-triggers/{id}/disable`, `POST /webhook-triggers/{id}/rotate`, `POST /webhook-triggers/{id}/archive`, `GET /webhook-triggers/{id}/events`, `GET /webhook-deliveries`, `GET /webhook-deliveries/{id}` | The hook route is authenticated by its signature alone |
| Knowledge base | `GET /embedding-models`, `GET /knowledge-upload-limits`, `GET/POST /knowledge-bases`, `GET/PATCH/DELETE /knowledge-bases/{id}`, `GET /knowledge-bases/{id}/documents`, `GET/PUT/DELETE /knowledge-bases/{id}/documents/{key}`, `POST /knowledge-bases/{id}/documents/{key}/reingest`, `POST /knowledge-bases/{id}/documents/{key}/reextract`, `POST /knowledge-bases/{id}/reextract`, `POST/DELETE /knowledge-bases/{id}/reindex`, `POST /knowledge-bases/{id}/search`, `GET /knowledge-bases/{id}/images/{sha256}` | |
| Knowledge source | `GET /kb-sources/adapters`, `GET /kb-sources/workflow-template`, `GET/POST /settings/connections`, `GET /settings/connections/services`, `POST /settings/connections/test`, `GET/PATCH/DELETE /settings/connections/{id}`, `POST /settings/connections/{id}/check`, `GET/POST /knowledge-bases/{id}/sources`, `GET/PATCH /knowledge-bases/{id}/sources/{source_id}`, `POST /knowledge-bases/{id}/sources/{source_id}/sync`, `GET /knowledge-bases/{id}/sources/{source_id}/syncs`, `GET /knowledge-bases/{id}/sources/{source_id}/syncs/{run_id}` | |
| Memory | `GET/PUT/DELETE /conversations/{id}/memory/working`, `GET /agents/{id}/memory/working`, `GET/PUT/DELETE /agents/{id}/memory/resources/{rid}/working`, `GET/DELETE /conversations/{id}/memory/observations`, `DELETE /conversations/{id}/memory/observations/{observation_id}`, `DELETE /agents/{id}/memory/resources/{rid}`, `DELETE /memory/resources/{rid}` | The last two are forgetting |
| Shared memory | `GET/POST /memory-stores`, `GET/PATCH /memory-stores/{id}`, `POST /memory-stores/{id}/archive`, `GET /memory-stores/{id}/records`, `GET/DELETE /memory-stores/{id}/records/{record_id}`, `POST /memory-stores/{id}/recall` | |
| Processor | `GET /processors`, `POST /processors/test`, `GET /processor-results` | |
| Evaluation | `GET /eval-suites`, `GET/PATCH/DELETE /eval-suites/{id}`, `GET/POST /eval-suites/{id}/cases`, `GET/PATCH/DELETE /eval-suites/{id}/cases/{case_id}`, `GET /eval-suites/{id}/export`, `POST /eval-suites/{id}/import`, `GET/POST /agents/{id}/eval-suites`, `GET/POST /agents/{id}/evals/runs`, `GET /agents/{id}/evals/runs/{run_id}`, `GET /agents/{id}/evals/runs/{run_id}/results`, `GET /agents/{id}/evals/compare`, `GET /agents/{id}/evals/warnings`, `GET/POST /workflows/{id}/evals/suites`, `GET/POST /workflows/{id}/evals/runs`, `GET /evals/runs`, `GET /evals/scorers` | Workflow run details mirror the agent ones |
| Scorer | `GET/POST /scorers`, `GET/PATCH/DELETE /scorers/{id}`, `GET /scorers/judge-budget`, `GET /agents/{id}/scorers`, `PUT/DELETE /agents/{id}/scorers/{scorer_id}`, `POST /agents/{id}/scorer-suggestions`, `POST /workflows/{id}/scorer-suggestions` | |
| Architect | `GET/POST /architect`, `GET /architect/options`, `POST /architect/draft`, `POST /architect/draft-workflow`, `POST /architect/agents`, `POST /architect/workflows`, `GET /architect/workflows/{ref}`, `PUT /architect/model`, `GET /capabilities`, `GET /capabilities/{id}`, `GET /system-context` | |
| Run subscription | `GET/POST /run-subscriptions`, `GET/PATCH/DELETE /run-subscriptions/{id}`, `GET /run-subscriptions/{id}/deliveries` | |
| Secret | `GET /secrets`, `PUT/DELETE /secrets/{name}`, `PUT /secrets/{name}/tags`, `GET /secrets/{name}/usages` | Signed-in people only |
| Connected account | `GET /app-directory`, `GET/POST /apps`, `GET/PATCH/DELETE /apps/{app}`, `GET /oauth-clients`, `PUT /oauth-clients/{provider}`, `GET /me/connections`, `POST /me/apps/{app}/connect`, `POST /me/apps/{app}/disconnect`, `GET /me/apps/{app}/disconnect-preview`, `POST /me/apps/{app}/accounts/{account_id}/default`, `POST /me/accounts/{account_id}/check`, `POST /me/accounts/{account_id}/disconnect`, `POST /me/connect-flows/{flow_id}`, `GET /oauth/callback` | |
| Identity and access | `GET /iam/capabilities`, `GET /iam/explain`, `GET /iam/implied-permissions`, `GET /iam/access/{kind}/{id}`, `POST/DELETE /iam/access/{kind}/{id}/grants`, `GET/POST /iam/members`, `PATCH/DELETE /iam/members/{id}`, `GET/DELETE /iam/members/{id}/connections`, `GET/POST /iam/me/api-keys`, `DELETE /iam/me/api-keys/{key_id}`, `GET/POST /api-keys`, `DELETE /api-keys/{key_id}`, `POST/DELETE /agents/{id}/grants`, `POST/DELETE /workflows/{id}/grants`, `GET /agents/{id}/access`, `GET /workflows/{id}/access`, `GET /workflows/{id}/publish-grants`, `GET /workflows/{id}/secrets-used`, `GET /audit` | |
| Built-in admin | `GET /auth/local`, `POST /auth/local/setup`, `POST /auth/local/sign-in`, `POST /auth/local/refresh`, `POST /auth/local/sign-out`, `POST /auth/local/password` | 404 without the plug-in |
| External access | `GET /agent-access`, `GET/POST /agent-access/clients`, `GET/PATCH /agent-access/clients/{id}`, `POST /agent-access/clients/{id}/keys`, `DELETE /agent-access/clients/{id}/keys/{key_id}`, `POST /agent-access/clients/{id}/cancel-runs`, `GET/POST /agent-access/exports`, `GET/PATCH /agent-access/exports/{id}`, `POST /agent-access/exports/{id}/enable`, `POST /agent-access/exports/{id}/disable`, `GET/PUT /agent-access/a2a-endpoint`, `POST /agent-access/a2a-endpoint/rotate` | Management, for people |
| External surface | `POST /external/mcp`, `GET /external/a2a/{endpoint_id}/.well-known/agent-card.json`, `POST /external/a2a/{endpoint_id}/rpc`, `GET /external/a2a/{endpoint_id}/skills/{skill}/.well-known/agent-card.json`, `POST /external/a2a/{endpoint_id}/skills/{skill}/rpc` | 404 while off |
| MCP control and OAuth | `POST /mcp`, `GET /mcp-oauth/authorize`, `POST /mcp-oauth/token`, `POST /mcp-oauth/revoke`, `GET /mcp-oauth/protected-resource`, `GET /mcp-oauth/.well-known/oauth-authorization-server`, `GET /agent-access/oauth/grants`, `DELETE /agent-access/oauth/grants/{id}`, `POST /agent-access/oauth/requests/lookup`, `POST /agent-access/oauth/requests/{id}/approve`, `POST /agent-access/oauth/requests/{id}/deny`, `GET/POST /platform/oauth-clients`, `PATCH/DELETE /platform/oauth-clients/{id}` | `/mcp-oauth` only when on |
| AG-UI | `GET/POST /ag-ui/agents/{id}`, `GET /ag-ui/agents/{id}/threads/{thread_id}`, `POST /ag-ui/agents/{id}/threads/{thread_id}/messages`, `GET /ag-ui/agents/{id}/threads/{thread_id}/runs/{run_id}/stream`, `POST /ag-ui/workflows/{id}`, `GET /ag-ui/workflows/{id}/threads/{thread_id}`, `GET /ag-ui/workflows/{id}/threads/{thread_id}/runs/{run_id}/stream`, `POST /ag-ui/attachments`, `GET/DELETE /ag-ui/attachments/{id}` | SSE of AG-UI events |
| Metrics, logs, traces | `GET /metrics/summary`, `GET /metrics/timeseries`, `GET /metrics/breakdown`, `GET /logs`, `GET /traces`, `GET /traces/{id}`, `GET/POST /traces/{id}/feedback`, `GET /spans`, `POST /otlp/v1/traces` | Logs query Loki |
| Health | `GET /healthz` | No authentication |

The interactive API schema (`/openapi.json`, `/docs`) is served in `dev` mode only.

### Event stream (SSE)

`GET /runs/{id}/stream` returns `text/event-stream`. The client states the last sequence number it has received with the `Last-Event-ID` header or `?after_seq=` (the header takes precedence; the default is -1). The server first replays the durable events after that number, then sends live events and token deltas. Every 10 seconds it sends a `: heartbeat` comment. An `end` event closes the stream. Durable events and transient deltas travel from the Worker to the API through Postgres `NOTIFY`.

Event kinds (in `event_key` form): `start`, `model:{n}:final`, `tool:{call_id}:call`, `tool:{call_id}:result`, `step:{step_id}:...` for workflow steps and loop iterations, processor, memory and embedding records, approval requests and decisions, `end`.

### Workflows and queues (internal)

| DBOS workflow | Trigger | Queue |
| --- | --- | --- |
| `eap.agent_run` | Agent run, conversation turn, agent step, agent tool call | `eap-agent-runs-fair` (partitioned by tenant) |
| `eap.tool_run`, `eap.eval_run`, `eap.kb_source_sync`, `eap.score_run_on_demand` | Tool test, evaluation, source sync, scoring on demand | `eap-agent-runs-fair` |
| `eap.workflow_run`, `eap.workflow_branch`, `eap.workflow_iteration` | Workflow run, parallel branch, loop iteration | `eap-agent-runs-fair`; children are started by their parent |
| `eap.kb_ingest` | Document upload, re-ingest, reindex | `eap-kb-ingest-fair` (2 per Worker) |
| `eap.memory_observe_run` | After a turn ends | `eap-memory-observe` (1 per conversation) |
| `eap.schedule_tick`, `eap.run_subscriptions`, `eap.agent_messages`, `eap.external_run_sweep`, `eap.stranded_runs`, `eap.cancel_reconcile` | Short schedules: starting and repairing runs | Scheduled workflows |
| `eap.memory_retention`, `eap.audit_retention`, `eap.attachment_retention`, `eap.history_retention`, `eap.history_scrub` | Cleanup schedules | Scheduled workflows |
| `eap.iam_link_outbox`, `eap.iam_link_reconcile`, `eap.mcp_catalog_mirror`, `eap.mcp_runtime_sweep` | Authorization links, MCP catalog and managed servers | Scheduled workflows |

The queues `eap-agent-runs` and `eap-kb-ingest` are kept so that runs queued before an upgrade finish.

## Data model summary

There are two databases in the same Postgres: `eap_app` (product data, managed by Alembic) and `eap_dbos` (DBOS system tables: workflow state, step outputs, queues). Tenant data carries `tenant_id`, and child tables are bound to the tenant by composite foreign keys. A few platform-wide tables, such as the MCP catalog and worker state, have no tenant.

| Area | Tables |
| --- | --- |
| Definitions | `agents`, `agent_versions`, `workflows`, `workflow_versions`, `definition_provenance`, `workflow_explanations`, `capability_snapshots`, `workflow_imports`, `workflow_import_sessions`, `workflow_import_drafts`, `workflow_import_resolutions` |
| Runs | `runs`, `execution_events`, `run_model_requests`, `side_effects`, `pending_approvals`, `operation_proposals`, `ag_ui_runs`, `spans`, `trace_feedback` |
| Automation | `workflow_schedules`, `run_subscriptions`, `run_subscription_deliveries`, `agent_workflows`, `agent_action_assessments`, `agent_links`, `agent_messages`, `worker_executors`, `worker_state`, `restore_quiesce` |
| Conversations and memory | `conversations`, `chat_attachments`, `message_feedback`, `working_memories`, `memory_observations`, `message_embeddings`, `memory_forget_watermarks`, `memory_stores`, `memory_records`, `workflow_history_scrubs` |
| Knowledge | `knowledge_bases`, `kb_documents`, `kb_chunks`, `kb_sources`, `kb_source_syncs`, `kb_source_records`, `kb_entities`, `kb_entity_identifiers`, `kb_entity_parameters`, `kb_entity_documents`, `kb_original_blobs`, `settings_connections` |
| Evaluation | `eval_suites`, `eval_cases`, `eval_case_results`, `scorers`, `agent_scorers` |
| Tools, secrets, accounts | `mcp_servers`, `mcp_server_secrets`, `mcp_runtimes`, `mcp_catalog_entries`, `tenant_secrets`, `integration_oauth_clients`, `integration_apps`, `connected_accounts`, `app_connections`, `oauth_flows`, `model_capability_probes` |
| Access | `api_keys`, `audit_log`, `authz_link_outbox`, `member_admin_removals`, `webhook_triggers`, `webhook_trigger_events`, `webhook_deliveries`, `external_clients`, `workflow_exports`, `external_endpoints`, `external_runs`, `mcp_oauth_clients`, `mcp_oauth_requests`, `mcp_oauth_grants`, `mcp_oauth_codes`, `mcp_oauth_tokens`, `rate_limit_buckets`, `concurrency_leases` |
| Demo tool | `fake_external_tickets`, `fake_external_ticket_calls` |

The built-in admin plug-in keeps its own `iam_localadmin_*` tables in its own migration branch.

Core relations: `agents` 1—n `agent_versions`; `agents` 1—n `runs` (a run is bound to a version number or to `draft_spec`); `runs` 1—n `execution_events` (`seq` continuous, `event_key` unique); `runs` 1—n `run_model_requests`; `runs` 1—n `side_effects` (key = `run_id:tool_call_id`); `runs` relate to themselves (`parent_run_id`); `conversations` 1—n `runs` (`turn`); `knowledge_bases` 1—n `kb_documents` 1—n `kb_chunks`.

State machine of `runs.status`: `queued` → `running` → `completed` | `skipped` | `failed` | `needs_attention`. A terminal state carries `finished_at` and the usage totals. `recovering`, `waiting_approval` and `sleeping` are display states of a running run and are not stored.

## Acceptance criteria

All of the following must pass for this version to be accepted. Criteria 1 to 3 are decided by automation. Criteria 4 to 7 are done by a person walking through them once on a development stack. Criterion 8 is a review.

1. `bash scripts/test.sh` passes with no skips: import-linter, all pytest suites (including `tests/recovery`), the API suite against a real Postgres, Studio vitest, the dev-stack lifecycle script, and, with Docker running, the pgvector upgrade script and the AG-UI smoke test.
2. In every scenario of the crash matrix: external effects happen as often as NFR-2 allows; `seq` is continuous with no duplicates; the run ends in the expected status; SSE replay matches the database.
3. The CI and Compose quick start workflows are green on main.
4. Browser check: create an agent → publish → chat with it using `test:ticket` and see two model requests with tokens and cost → the trace shows the span tree → log search finds the run (with Loki) → the metrics page count increases.
5. Workflow check: create a flow with an agent step, a branch and an approval → run it → it stops at the approval step → restart the Worker → approve in Studio → the flow continues to the end. There is one decision event.
6. Knowledge and memory check: upload a Markdown document → ingest completes → the agent answers with `retrieve` and citations → update working memory in a conversation → the memory view shows it → after the user's memory is forgotten, it is gone.
7. Studio: usable at 1440 / 1024 / 768 / 400 px, in light and dark themes, and with the keyboard only. Lighthouse accessibility ≥ 95. No brand words.
8. The final whole-branch review has no unresolved Critical or Important finding.

## Planned

The code does not have the items below. They are not part of the acceptance basis.

| Item | Description |
| --- | --- |
| Agents use connected accounts | Lending a person's connection to an agent or workflow ([design](./connected-accounts.md)) |
| Forgetting on identity events | The rest of FR-11.7 |
| `wait_event` step | A webhook or event wakes a waiting workflow |
| A2A agent step | A workflow calls an agent outside the platform |
| More external access | A2A streaming and push notifications; input answered by the external caller |
| More webhook formats | Stripe and Slack signature presets |
| Shared memory curation | Consolidation, promotion from private to shared memory with approval, scanning before a write |
| Office documents | Word, Excel and PowerPoint as knowledge base documents |
| Tenant budgets and quotas | Limits across the runs of a tenant (limits per run and for external access exist) |
| Authoring aids | Dry run, re-run from a step, tool mocks, publishing gated on evaluation results |
| Connectors and clients | Notification connectors, a client SDK, a local runner |
| Operations | Alerts on repeated failures, export of definitions as a bundle, prompt-injection detection |

Out of scope: tenant-supplied code running in the Worker; putting the queue or the vectors on services outside Postgres; running an agent synchronously inside the request thread.
