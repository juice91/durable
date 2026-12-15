# eap-worker

Durable agent runs for the Enterprise Agent Platform: one generic Pydantic AI agent (`eap-agent`,
`DBOSDurability`) driven by the DBOS workflow `eap.agent_run` on the run queue (below), per the
"Run hand-off contract" in an internal design note.

Run it: `uv run python -m eap_worker` (blocks), or `bash scripts/dev-worker.sh` for a restart loop
that recovers the previous process's pending runs (fixed `EAP_EXECUTOR_ID`). Configuration is in
`.env.example`.

The worker never creates tables: at startup it checks that `eap_app` is at the latest Alembic
migration and exits with `database schema is not at the latest migration; run: uv run alembic -c
packages/db/alembic.ini upgrade head` if not (see `packages/db/README.md`).

## Taking over a worker that is gone

A restarted worker recovers its own pending runs (DBOS, by `EAP_EXECUTOR_ID`). For an executor that does not come
back (a scale-down, a lost pod), `eap_worker.executor_takeover` lets a live worker do it: each worker records a
heartbeat in `worker_executors` (before DBOS launches, then on its own thread and connections), and sweeps for
executors of its DBOS system schema and `EAP_APP_VERSION` silent longer than `EAP_EXECUTOR_STALE_SECONDS`. Under a
row lock on the silent executor, it runs DBOS 3.5.0's recovery for that id, which re-enqueues the pending
workflows; whoever dequeues one replays its checkpointed steps. A resumed executor that was judged gone cannot
record a step or an outcome for a taken-over workflow (DBOS's ownership token). On a DBOS upgrade, check
`dbos_recover`: it calls the private `DBOS._recover_pending_workflows`.

Settings: [docs/configuration.md](../../docs/configuration.md).

## Database errors and stranded runs

**Retries.** The steps that only read or write the database (start, event appends, finish, step begin, approvals,
child resolution, eval records) retry a transient error (`eap_run_store.is_transient`: serialization failure or
deadlock, a lost or refused connection, an exhausted pool, PgBouncer's `query_wait_timeout`) eight times, the delay
doubling from 0.5 s: about a minute of waiting. Any other error fails at once. DBOS records one result per step, so
the retries change no step layout. Add `**DB_STEP_RETRY` (`eap_worker.db_retry`) only to a step that a second
execution cannot duplicate anything of; never to one that calls a model, a tool or another service.

**Lost hand-offs.** The API records a run (one commit) and then enqueues its workflow, so a crash between the two leaves
a `queued` run with no workflow. `eap.stranded_runs` launches it as recorded (what a client's retry does; the workflow id
is the run id, so a retry or another tick attaches to the one workflow) once it has been quiet for
`EAP_STRANDED_RUNS_HANDOFF_GRACE_SECONDS` (60), and before `_MISSING_GRACE_SECONDS` closes it: kinds `agent`,
`workflow`, `tool`, `eval` and `kb_ingest`, from the row alone (`eap_run_store.handoff_relaunch`, enqueued by
`eap_worker.run_handoff` through a `DBOSClient`, as the API's launcher does: the worker cannot import `eap_api`, and
`tests/ci/test_handoff_relaunch_parity.py` keeps the two equal). Each attempt is audited (`run.handoff_relaunch`) and
counted from that audit row; `_HANDOFF_ATTEMPTS` (3) per run, `_HANDOFF_LIMIT` (20) per tick, one grace between two
attempts of a run. Never launched: a run with a cancel request, a child run, a scheduled run, a run another sweep starts
(external clients, run subscriptions, agent messages), a `kb_source_sync` run (its request's retry starts it), a run
whose agent or workflow version is gone. What is not launched, or still has no workflow after the attempts, is finished
as below.

**Stranded runs.** A run whose workflow ended without finishing it (an outage longer than the retries, an `ERROR`,
`CANCELLED` or `MAX_RECOVERY_ATTEMPTS_EXCEEDED` workflow, or none at all) is finished by the scheduled
`eap.stranded_runs`: `failed` with `error_code` `run_stranded`, or `needs_attention` while a side effect's outcome is
unknown; a run that already has its `end` event gets the status that event fixes. Each is audited (`run.reconcile`,
by `system:stranded-runs`), and a knowledge base ingest or source sync leaves its document, reindex or sync failed.
Live workflows (`PENDING`, `ENQUEUED`, `DELAYED`, `SUSPENDED`) are never touched, nor is a `SUCCESS` one, a run
with a heartbeat or change inside the grace, a cancel `eap.cancel_reconcile` finishes, an absent child of an
unfinished run, or a queued run another sweep still starts. Settings:
`EAP_STRANDED_RUNS_SCHEDULE`, `_GRACE_SECONDS` (300), `_MISSING_GRACE_SECONDS` (900), `_LIMIT`, `_HANDOFF_GRACE_SECONDS`
(60), `_HANDOFF_ATTEMPTS` (3; 0 turns the launch off), `_HANDOFF_LIMIT` (20)
([docs/configuration-tuning.md](../../docs/configuration-tuning.md)).

The first sweep after an upgrade also finishes the runs that were already stranded. The API and the workers must use
the same DBOS system database and schema, as they already must: a run DBOS does not know counts as absent.

## Models

A spec's `model: {provider, name}` becomes the model id `provider:name`, resolved inside each
model step:

- `test:ticket`, `test:first-tool`, `test:history`, `test:<anything>` — deterministic scripted models
  used by tests. `test:history` answers with every user prompt it was given, which shows the
  conversation history a turn received.
- `litellm:<name>` — OpenAI-compatible gateway (SDK retries off; the DBOS model step retries).
  Base URL from `EAP_LITELLM_BASE_URL` (fallback `OPENAI_BASE_URL`), key from
  `EAP_LITELLM_API_KEY` (fallback `LITELLM_API_KEY`). The platform key is scoped to
  `qwen3.8-thinking` (a reasoning model): `{provider: "litellm", name: "qwen3.8-thinking"}`.
  Load the key into your shell, never into a file:
  `export LITELLM_API_KEY="$(sops -d <your-secrets-file> | jq -r .LITELLM_API_KEY)"`.

  The public URL `https://llm-gateway.example.com/v1` sits behind a proxy that cuts any single
  request at ~300 s. For local development use the SSH tunnel `http://127.0.0.1:14001/v1`, which
  has no such limit.

## Conversations

A run that is a conversation turn is enqueued with the same six arguments as any run; its row carries
`conversation_id` and `turn`. `eap.start_run` returns that link (checkpointed), and for a turn the
workflow then runs `eap.load_history`: the conversation's earlier **completed** turns' stored
messages (`runs.messages`, written once by `eap.finish_run`), oldest first, capped at
`EAP_MAX_HISTORY_BYTES` (default 1 000 000; the oldest whole turns are dropped first). The step's
output is the `message_history` passed to `agent.iter`, so a recovered turn replays exactly the
history its first attempt had. A run without a conversation skips the step and keeps the milestone 1
step layout.

## The run queue

Agent, tool, workflow, eval, score and knowledge-base source sync runs are queued on
`eap-agent-runs-fair` (`eap_schemas.run_queue`), partitioned by tenant: the API, the schedule tick
(schedules), the external run sweep and the `kb.source.sync` and `architect.start_eval_run` tools
enqueue there with the tenant id as partition key. Every worker caps it (`eap_worker.run_queue`):

| Setting | Default | Cap |
|---|---|---|
| `EAP_RUN_QUEUE_WORKER_CONCURRENCY` | 32 (1 to 1000) | Runs one worker executes at once |
| `EAP_RUN_QUEUE_TENANT_CONCURRENCY` | 16, or the worker cap if smaller (1 to the worker cap) | Of those, runs of one tenant |

Both are per worker process, not across the deployment, and are stored with the queue in the DBOS
database: give every worker the same values. A bad value stops the worker at start.

- **What takes a slot.** A run the worker takes from the queue. Child runs (sub-workflows, agents
  and workflows as tools, eval cases, parallel branches, loop iterations) start in their parent's
  process and take none of their own, so the work in a process can exceed the cap by the children
  its runs fan out to (bounded by the specs' own limits, e.g. an eval's `max_concurrency`). Queuing
  them would let parents hold every slot their children need.
- **What waits for free.** A run waiting for a person (approval, input, pause, tool approval), in a
  `sleep` step or in `workflow.run.wait` gives its slot back, and so do the runs awaiting it. It
  counts again when it goes on, so a worker can briefly be over a cap after several resume at once;
  it takes nothing new until it is below. DBOS 3.5 has no public way to do this: `run_queue.install`
  replaces the process's registry of running workflows (a private attribute), and the worker refuses
  to start if a DBOS upgrade changes it. After a restart, recovered runs go back through the queue,
  so more runs than the cap are resumed a poll at a time.
- **Not covered.** A run that waits inside one step for another queued run without declaring it (an
  agent calling the platform's own API or MCP control endpoint and waiting) keeps its slot.
- **Latency.** A run beyond a cap stays `queued`. That includes interactive ones (chat turns,
  Architect drafts, whose API request waits up to 60 s) when their tenant is at its cap.
- **`max_executor_threads` is not set.** DBOS runs every workflow's `asyncio.to_thread` offloads,
  sync steps, sync workflows and recovery on one thread pool; under a cap, a thread waiting for work
  that needs another thread can stall the worker. The caps above bound the load instead.

### Upgrade from the unpartitioned queue (deploy note)

A DBOS queue is partitioned or not, and a partitioned queue never dequeues a workflow without a
partition key, so the partitioned queue has a new name. `eap-agent-runs` stays registered,
unpartitioned, with the same per-worker cap, so runs enqueued (or recovered) there still run;
nothing new is enqueued on it. While it drains, a worker can run up to the worker cap from each of
the two queues. As for the ingest queue below: do not mix worker versions (an old worker also polls
the new queue's row), start the new workers before the new API, and remove the old queue only once no
old API runs and no workflow on it is `ENQUEUED` or `PENDING`.

## Changing a workflow

A deploy (`deploy/scripts/up.sh`) stops the workers, migrates and starts new ones, which resume the runs that were in
flight. That works only while the new code replays what the old code
recorded: the same steps in the same order, with results it can still read.

**The layout record.** `eap_worker.layout` computes a fingerprint of what recovery replays: every `@DBOS.workflow`
and, transitively, every definition it refers to in `eap_worker`, `eap_runtime`, `eap_schemas`, `eap_processors` and
`eap_kb_sources` (helpers, capabilities, tools, models, constants; not the settings registry, `eap_schemas.settings`,
which reads the environment and replays nothing), compared as syntax trees without comments and
docstrings; of a `@DBOS.step` only its name and result type; and the versions of `dbos`, `pydantic-ai-slim`,
`pydantic-graph` and `pydantic`. It is committed as `workflow_layout.json`, and CI fails a pull request whose layout
differs from the base branch's unless the change says why it is safe:

| The change | What to do |
|---|---|
| It adds, removes, renames or reorders operations, and older runs must keep the old ones | Put it behind a patch marker, `if await DBOS.patch_async("name"):` (`DBOS.patch` in sync code), keep the old branch, then `uv run python -m eap_worker.layout --write`. Later, `DBOS.deprecate_patch` and then remove the marker once no old run is left |
| It cannot alter any recorded operation or value (a refactor, a log line, a new optional field nothing older reads) | `uv run python -m eap_worker.layout --write --compatible <name> --reason "why"` |
| Older runs cannot be recovered by the new build | `uv run python -m eap_worker.layout --write --breaking <name> --reason "why"`. The deploy then starts the new build as a new application version beside the old workers, which finish their runs |

A declaration is a file of its own in `workflow_layout_changes/`; never edit or delete one that is on `main`. After
merging `main` into a branch, run `--write` again if the record conflicts or `--check` fails.

**`agent_run`'s arguments are frozen.** DBOS stores the six positional inputs of `eap.agent_run` and replays them into the new
build, and the API and the worker deploy at different times, so its signature (names, order, types, defaults) never
changes. It is defined once, as `eap_schemas.agent_run.AgentRunArgs`; start the workflow only through it: build it with
keywords and pass `*args.positional()` (`DBOS.start_workflow_async(agent_run, *args.positional())`,
`run_queue.start_run(agent_run, run_id, tenant_id, *args.positional())`, `client.enqueue(options, *args.positional())`),
never as keyword arguments to DBOS and never by writing the six values out. `worker_tests/test_agent_run_args.py` holds
the signature to the dataclass and scans `apps/`, `packages/`, `plugins/` and `tests/` for any other shape.

**A new per-run option is never a new workflow argument.** The per-run options of a `runs` row are one object,
`eap_schemas.run_options.RunOptions`, and a new one takes four steps, nothing else:

1. A nullable `runs` column (an expand-only migration, `packages/db/README.md`) and its `RunModel` attribute. Until step 2 the
   guard test `run_store_tests/test_run_options_columns.py` fails on the undecided column.
2. A `RunOptions` field of the same name, declared with `option(inherit=...)`: `inherit=True` if a child run (an agent step's
   run, an agent- or workflow-tool child, an eval case's run) keeps its parent's value, `False` if it gets the default.
   Decide it once here; no creation site decides it again (`RunOptions.for_child()`, which the store applies when a child
   creator is not given the child's options). A column that is not an option (identity, target, result, provenance) is
   listed in `eap_run_store.run_options.NOT_OPTIONS` with its reason instead.
3. Its use: whoever creates a run builds `RunOptions(...)` with keywords and passes it as `options=` (`create_run`,
   `create_turn`, `create_workflow_run`, `create_eval_run`, the derived-run creators); `start_run_step` copies the column
   into `RunLink` as a new key that is optional in the type and read with `.get(...)`, so a checkpoint recorded without it
   reads as the default; never rename or drop a key. If callers set it through the API, add it to the request schema and to
   `eap_api.services.run_options.RunOptions.stored`.
4. A test for the new behaviour; `run_store_tests/test_run_options_children.py` already checks that each child creator gives a
   child exactly the options its parent's flags allow.

**What the check cannot see.** It reads source: a value that a step builds and workflow code reads (a new dictionary
key that older recordings lack), a function looked up by a string, or a change inside another library is not detected.
Think about old recordings when you change what a step returns. A patched or "compatible" declaration is your statement,
not something CI can verify; the SIGTERM recovery tests (`worker_tests/test_workflow_sigterm_recovery.py`) show how to
prove one.

## Beside an older release

After an incompatible release, workers of the previous one keep running until their runs end, which can be months
(approvals, `sleep`). A worker knows whether it is current from `EAP_CURRENT_APP_VERSION` (unset: it is). A current one
makes its version DBOS's latest at start and applies the schedules; any other only finishes the workflows of its own
`EAP_APP_VERSION`. `EAP_WORKER_NEWER_SCHEMA=allow` lets it start on a database a later release migrated.
`python -m eap_worker.versions list|promote <version>` shows the versions and moves "latest" back by hand.

A change must keep the older workers working:

- migrations expand only ([packages/db/README.md](../../packages/db/README.md), "Compatible migrations");
- a DBOS queue whose partitioning changes gets a new name (the old workers' queued runs have no key for it);
- what the API sends to a running workflow (DBOS message topics and payloads, run events it waits for) stays readable by
  the older build, or the change adds a second form;
- the API routes a running workflow calls (the control endpoint, internal authorization) keep answering the older build;
- settings an older build reads stay valid for it: it reads the new ConfigMaps when a pod restarts.

## Upgrading

The API enqueues runs on the run queue; workers run them. Order a deploy so no run is picked up
by a worker that does not understand it:

1. **Run the migrations** first: `uv run alembic -c packages/db/alembic.ini upgrade head` (this
   release adds `0008_run_usage`, `0009_version_restored_from` and `0010_run_options`). The API and
   the worker each start only at the exact revision they were built for, so after the migration
   old processes keep running but cannot restart.
2. **Deploy the workers before the API**, or drain the queue first (no queued or running runs).
   Workers from before this release ignore a run's model override and request context, and fail
   runs of specs with processors.
3. **Drain the queue before deploying if any in-flight run's spec has processors.** Processors add
   DBOS steps (`eap.input_processors`, `eap.output_processors`, `eap-moderator`), so such a run
   started by an older worker fails recovery on a step-name mismatch. Runs of specs without
   processors keep their step layout and recover across the deploy.
4. **Drain the queue before downgrading `0010_run_options`.** The downgrade deletes draft test runs,
   and an older worker's `eap.start_run` safety net would re-create an in-flight one as a
   published-version run with `agent_version = 0`.

`EAP_APP_VERSION` (default `m1`; the deploy manifests set it on the API and on each worker StatefulSet) is the DBOS application version. The API enqueues with it and a
worker dequeues and recovers only workflows recorded with its own value, so the API and its workers
must always share it.

**`deploy/scripts/up.sh` chooses how.** When the layout allows it ("Changing a workflow"), it stops the workers,
migrates, starts the new ones and rolls the API: in-flight runs resume. Otherwise it starts the new release as a new
application version beside the old workers ("Beside an older release"). A drain (stop new runs, let the queue empty,
migrate, deploy the workers, then the API) is done on request. The notes below that ask for a drain are releases whose
changes the layout record would declare breaking.

**Ingestion runs do not need the drain.** `deploy/scripts/up.sh` leaves `kb_ingest` runs out of the
drain count (`PYDANTICOS_DRAIN_EXCLUDE_KINDS`, default `kb_ingest`): they are idempotent per document,
their steps are unchanged across releases, and they recover on the restarted worker. A catalogue sync
queues hundreds of them, so waiting for them would block every deploy. When a release changes the
`eap.kb_ingest*` step names or order, set `PYDANTICOS_DRAIN_EXCLUDE_KINDS=""` for that deploy so they
drain like every other run.

**Sleeping workflow runs do not need the drain either.** A run waiting in a `sleep` step may sleep for days; `up.sh`
leaves it out and the new workers wait for the rest. As with a run parked on an approval, a release that changes the
workflow interpreter's step order must still recover it.

## Settings (RAG and memory)

All optional; the commented defaults are in `.dev.env.example`. The worker parses every one of them
at start (`eap_worker.app.validate_startup`, before DBOS launches or recovers anything), so a bad
value stops the worker instead of failing each run.

| Setting | Default | What it does |
|---|---|---|
| `EAP_ALLOWED_EMBEDDING_MODELS` | `test:*` | Embedding model allowlist, `provider:name=dimensions` entries (e.g. `litellm:Qwen3-VL-Embedding-8B-mlx-8bit=1024`); checked before every embedding call. Must match the API's |
| `EAP_EMBEDDING_QUERY_INSTRUCTIONS` | none | JSON `{model_id: instruction}`: the instruction prefixed to search queries (never to documents) |
| `EAP_LITELLM_EMBEDDING_BASE_URL`, `EAP_LITELLM_EMBEDDING_API_KEY` | the chat gateway's URL and key | A separate gateway or virtual key for `litellm:*` embeddings. A URL other than the chat one requires its own key (the chat key is never sent to another host) |
| `EAP_OPENAI_EMBEDDING_API_KEY` | none | Key for `openai:*` embedding models (always `api.openai.com`, never `OPENAI_API_KEY`) |
| `EAP_EMBEDDING_MAX_BATCH_INPUTS`, `EAP_EMBEDDING_MAX_BATCH_TOKENS` | 32, 16384 | Caps per provider request; a larger call is split |
| `EAP_EMBEDDING_TIMEOUT_S` | 120 | Per provider request (transport retries off; the step retries) |
| `EAP_RECALL_TIMEOUT_S` | 8 | Deadline of each pre-turn recall query attempt |
| `EAP_MODEL_REQUEST_TIMEOUT_S` | 600 | The most a model provider may be silent: the wait for a streamed response's first output (reasoning tokens count) and each wait after it, or for a whole non-streamed answer. A request over it is not retried and the run fails `model_timeout`. A long answer that keeps arriving is not cut off |
| `EAP_KB_INGEST_CONCURRENCY` | 2 | `eap.kb_ingest` runs at once per worker, on the `eap-kb-ingest-fair` queue (partitioned by knowledge base; the same cap on the legacy `eap-kb-ingest`) |
| `EAP_KB_MAX_INGEST_TOKENS` | 2000000 | Per-run budget of un-cached approximate embedding tokens (`ingest_budget_exceeded` before any provider call) |
| `EAP_KB_MAX_PDF_PAGES` | 2000 (1 to 20000) | Pages a PDF may have; more fails the ingest `extraction_failed` (`extract_limit`) |
| `EAP_KB_EXTRACT_CPU_SECONDS` | 60 (1 to 3600) | `RLIMIT_CPU` of the extraction sandbox child; its wall timeout is twice this (`extract_timeout`) |
| `EAP_KB_EXTRACT_MEMORY_MB` | 1024 (256 to 65536) | `RLIMIT_AS` of the sandbox child, **Linux only** (macOS has no working `RLIMIT_AS`: there the input caps and the wall timeout bound it) |
| `EAP_KB_EXTRACT_CONCURRENCY` | 2 (1 to 64) | Sandbox children at once per worker process |
| `EAP_KB_EMBED_BATCH_CHUNKS` | 64 (max 128) | Un-embedded chunks per batch (`eap.kb_embed_call` + `eap.kb_embed_write`, or `eap.kb_embed_batch` for runs enqueued before P1.C5); the cap bounds the call step's checkpoint of float32 vectors (128 x 1536 x 4 bytes) |
| `EAP_MEMORY_MAX_ACTIVE_OBSERVATION_TOKENS` | 32000 (min 1000) | Reflector input cap (P1.C6), never below 2 x the spec's `reflect_after_tokens` nor `reflect_after_tokens` + the largest active row, so a normal reflection is never cut. Past it (a backlog left by failing reflections), only the newest active observations within the cap are sent, and the reflection **removes the older ones from the agent's memory** (they stay in the table as superseded rows), with one `memory_observe_trimmed` event (counts only). Lowering it discards memory content sooner. A bad value stops the worker at start |
| `EAP_MEMORY_RETENTION_DAYS` | unset | Retention in days (1 to 36500) of message embeddings and observations (by `created_at`) and conversation working memory (by `updated_at`); `off` removes the shared schedule. Unset on this worker: it schedules nothing and leaves another worker's schedule alone |
| `EAP_MEMORY_RETENTION_EMBEDDING_DAYS`, `_OBSERVATION_DAYS`, `_WORKING_MEMORY_DAYS` | `EAP_MEMORY_RETENTION_DAYS` | Per-kind override: days (1 to 36500) or `keep` |
| `EAP_MEMORY_RETENTION_RESOURCE_WORKING_MEMORY_DAYS` | unset (kept) | Opt-in retention of resource working memory, by `updated_at` |
| `EAP_MEMORY_RETENTION_SCHEDULE` | `0 3 * * *` | Cron (UTC) of `eap.memory_retention` |
| `EAP_MCP_CATALOG_SCHEDULE` | `0 15 * * * *` | Cron (UTC, with seconds) of `eap.mcp_catalog_mirror`, the hourly mirror of the official MCP registry into `mcp_catalog_entries`; `off` removes the schedule |
| `EAP_MCP_CATALOG_URL` | `https://registry.modelcontextprotocol.io/v0/servers` | Registry list endpoint (fetched through the outbound guard) |
| `EAP_MCP_CATALOG_PAGE_SIZE` | `100` | `limit` per registry page (1 to 100) |
| `EAP_MCP_CATALOG_MAX_PAGES` | `200` | Pages per run; a run that stops here marks nothing removed |
| `EAP_DBOS_HISTORY_RETENTION_DAYS` | unset (kept) | Delete DBOS history of finished workflows older than this, hourly (`eap.history_retention`); `off` removes the schedule. [Workflow history](../../docs/configuration.md#workflow-history) |
| `EAP_FORGET_SCRUBS_WORKFLOW_HISTORY` | on | Forgetting memory and deleting a conversation also scrub the runs' DBOS history; `0` turns it off |
| `EAP_WORKFLOW_HISTORY_SCRUB_TICK` | `*/30 * * * * *` | Cron (UTC, with seconds) of `eap.history_scrub`; `off` removes the schedule and pending scrubs wait. A new `@DBOS.step` is classified in `eap_worker.history_steps` |
| `EAP_MEMORY_RETENTION_BATCH_SIZE` | 500 (max 10000) | Rows or conversations per batch (one transaction, one step) |
| `EAP_MEMORY_RETENTION_MAX_STEPS` | 2000 | Steps per run, shared round-robin by the kinds |
| `EAP_ATTACHMENT_ORPHAN_HOURS` | 24 (1 to 8760) | Age in hours after which an unsent chat upload (no message references it) is deleted, row and blob, by `eap.attachment_retention`; linked attachments are never touched |
| `EAP_ATTACHMENT_RETENTION_SCHEDULE` | `0 30 3 * * *` | Cron of `eap.attachment_retention`, seconds first (daily 03:30 UTC); `off` removes the shared schedule. The BlobStore cannot list keys, so a blob whose row is already gone (a crash between the two deletes) is not found by this pass: use a bucket lifecycle rule on `attachments/` |

Configure every worker alike: a stored retention schedule with other settings is replaced (with a
warning) by the next worker that starts.

## Tests

`uv run pytest apps/worker -q` needs the dev Postgres (`bash scripts/dev-db.sh up`). Each
session uses a private DBOS system schema and a freshly migrated `eap_app` schema (the `eap_db`
pytest plugin), and drops both. `test_live_litellm.py` runs only when
`EAP_LITELLM_API_KEY` or `LITELLM_API_KEY` is set.

## Upgrading DBOS

The worker uses a few private DBOS symbols (the running-workflow registry, `_recover_pending_workflows`, some error
classes). `eap_worker/dbos_private.py` names each with its reason, and `worker_tests/test_dbos_private.py` pins their
shape, so `dbos` is capped below the next minor in `pyproject.toml`. To upgrade: raise the bound, run
`uv run pytest -p no:eap_db -q apps/worker/worker_tests/test_dbos_private.py`, fix what it names, then run the recovery
suite (`tests/recovery`, Postgres needed).

## Crash hook

`EAP_CRASH_AT` = `model_request` | `after_tool_call` | `after_event_write` calls `os._exit(137)` at
that point; see `src/eap_worker/crash.py` for exactly where.

## Upgrading

### RAG and memory milestone (RM, 2026-11)

Deploy the API and the worker together, in this order:

1. **Drain in-flight runs first.** Stop new runs (or stop the API), wait until no run is `queued`
   or `running` (`GET /api/v1/runs?status=queued,running` is empty), then stop the old workers.
   DBOS recovers a workflow by replaying its recorded step sequence, and this milestone changes it:
   - a conversation turn of an agent with `memory` runs `eap.load_memory` **instead of**
     `eap.load_history` (the same slot), and `eap.start_run` now records the conversation's
     `resource_id`. A turn whose `eap.start_run` was recorded by an older worker must not be
     recovered by the new one;
   - P0.17's processor steps (`eap.input_processors`, `eap.output_processors`) are part of the
     layout the new worker replays; a run started before them cannot be recovered by it either;
   - a turn of an agent with `memory.observational` no longer runs the observer steps itself: after
     `eap.finish_run` it enqueues the child workflow `eap.memory_observe_run` (id
     `{run_id}:memory-observe`, on `eap-memory-observe`) and records `DBOS.getResult`; the old
     `eap.memory_observe` / observer request / `eap.memory_observe_write` / `eap.memory_reflect`
     steps run inside that child. A turn recorded with the inline observer steps cannot be
     recovered by the new worker, and the reverse.

   A spec with neither `knowledge_bases` nor `memory` keeps its exact step names, so only memory
   turns are at risk, but drain everything: it is the only safe rule.
2. **Swap the Postgres image to pgvector** if the database still runs `postgres:17`: the dev stack
   uses `pgvector/pgvector:0.8.2-pg17-trixie`, which opens the same volume. Follow
   `packages/db/README.md` ("pgvector") step by step: it checks the compose project and volume
   before recreating the container, and takes an optional backup. pgvector 0.8.0 or later is
   required (iterative index scans).
3. **Migrate:** `uv run alembic -c packages/db/alembic.ini upgrade head` applies
   `0011_knowledge_bases` (knowledge bases, documents, chunks with partial HNSW indexes, the
   `kb_ingest` run kind, `run_model_requests.operation`), `0012_memory` (working memory and
   observations) and `0013_semantic_recall` (message embeddings). 0011 fails fast with a clear
   message when the `vector` extension is missing or older than 0.8.0. Workers refuse to start
   until the schema is at head.
4. **New queue `eap-kb-ingest`.** The API enqueues `eap.kb_ingest` (document ingests and
   reindexes) there, not on `eap-agent-runs`; every worker of this version listens on both, with at
   most `EAP_KB_INGEST_CONCURRENCY` (default 2) ingest runs per worker. An old worker does not
   listen on `eap-kb-ingest`, which is one more reason not to mix versions. Size
   `EAP_KB_MAX_INGEST_TOKENS` before the first reindex of a large knowledge base (the rule is in
   `.dev.env.example`).
5. **New queue `eap-memory-observe`.** Observational memory runs as `eap.memory_observe_run`, which
   each turn's `eap.agent_run` enqueues there with the conversation id as partition key; the queue
   is registered with `partition_concurrency=1`, so at most one observer runs per conversation
   across all workers (an overlapping observer never pays for a request it cannot write). Every
   worker of this version listens on `eap-agent-runs`, `eap-kb-ingest` and `eap-memory-observe`;
   an old worker listens on none of the new ones, and the turn that enqueued an observer waits for
   it, so drain (step 1) before switching versions, and keep a queue-wide stop on this one too: no
   `eap.memory_observe_run` may be `ENQUEUED` or `PENDING` when the old workers stop.
6. **New optional settings** (all in `.dev.env.example`): `EAP_ALLOWED_EMBEDDING_MODELS`,
   `EAP_EMBEDDING_QUERY_INSTRUCTIONS`, `EAP_KB_*`, the `EAP_LITELLM_EMBEDDING_*` pair, and
   `EAP_AUDIT_HASH_SALT` (set it per deployment so the forget audit log's resource hash cannot be
   looked up offline).

### RAG P1.C hardening (deploy note)

Drain in-flight runs before deploying (step 1 above still applies). What changes in the recorded
step layouts:

- **`post_turn_done` (P1.C1).** A completed conversation turn of a spec with
  `memory.semantic_recall` and/or `memory.observational` records one more `eap.append_event`
  (`memory:post_turn:{turn}`, `post_turn_done` {observe, index}) after its last post-turn step
  (`eap.memory_index`, or the observer's `DBOS.getResult`). It is appended after the recorded
  prefix, so an older run recovers, but drain anyway. Specs without those features are unchanged.
- **Reflection growth guard (P1.C6).** No new step. `eap.memory_observe` and
  `eap.memory_observe_write` now return ids and counts only (no rendered prompt); the observer and
  reflector prompts are rendered inside the model-request step. A plan recorded before the deploy
  still carries its prompt and is used as is, so a pending `eap.memory_observe_run` recovers.
  `eap.memory_reflect` may append a `memory_observe_trimmed` event
  (`EAP_MEMORY_MAX_ACTIVE_OBSERVATION_TOKENS`): only when failed reflections left a backlog past
  the cap (never below 2 x `reflect_after_tokens`), the oldest active observations are left out of
  the reflector's input AND superseded by the reflection, so they leave the agent's memory (the
  rows stay, with `superseded_by`). A render that finds its rows gone answers without a provider
  call (`memory_observe_failed` `observer_input_changed`).
- **Embed split (P1.C5).** Ingest and reindex runs created by the new API carry
  `"embed_split": true` in their input and embed each batch with `eap.kb_embed_call` then
  `eap.kb_embed_write` (instead of `eap.kb_embed_batch`), so a deadlock retry of the write never
  calls the provider again. Runs created before (no flag) keep `eap.kb_embed_batch` and recover
  unchanged. Do not mix versions: an old worker ignores the flag and records
  `eap.kb_embed_batch`, which a new worker could not replay for a flagged run, so drain and
  switch the API and workers together.
- **Access logs (P1.C2).** Run the API with `--no-access-log` (scripts/dev-lib.sh does): the API
  logs its own access line (`eap.access`) with the route template instead of the raw path, and
  never a query string.

### RAG P1.A uploads (deploy note)

- **Pre-deploy check: the reserved metadata key `eap` (P1.A1/P1.A4).** The new code rejects a
  document metadata key or an agent's knowledge base filter key named `eap` on write (upload, agent
  save and publish, 422) and also when stored rows are read back, so check that no stored row uses
  it before deploying. Every count must be 0 (`kb_chunks` only before the first P1 deploy: after it,
  worker-extracted chunks record their extractor there):

  ```sql
  SELECT count(*) FROM kb_documents WHERE metadata ? 'eap';
  SELECT count(*) FROM kb_chunks WHERE metadata ? 'eap';
  SELECT count(*) FROM agent_versions v CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(v.spec -> 'knowledge_bases') = 'array' THEN v.spec -> 'knowledge_bases' ELSE '[]'::jsonb END) r WHERE r -> 'filter' ? 'eap';
  SELECT count(*) FROM agents a CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(a.draft_spec -> 'knowledge_bases') = 'array' THEN a.draft_spec -> 'knowledge_bases' ELSE '[]'::jsonb END) r WHERE r -> 'filter' ? 'eap';
  SELECT count(*) FROM runs u CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(u.draft_spec -> 'knowledge_bases') = 'array' THEN u.draft_spec -> 'knowledge_bases' ELSE '[]'::jsonb END) r WHERE r -> 'filter' ? 'eap';
  ```

  The last one covers draft test runs: their stored target (`runs.draft_spec`) is validated as an
  `AgentSpec` whenever it is reloaded.
- **New knowledge bases use chunker v2** (`chunking.chunker_version` 2, `min_tokens` 64 unless
  given); existing ones keep their stored config until `POST /knowledge-bases/{id}/reextract
  {"chunker_version": 2}`. The ingest run input has no new key besides P1.C5's `embed_split`
  (`document_id`, `doc_version`, `embed_split`): the worker picks `eap.kb_extract_chunk` from the document's MIME type and the
  knowledge base's `chunking.extract`.
- **Uploads.** MIME types are stored canonical (`text/x-markdown` → `text/markdown`), so the first
  re-upload of an older document stored under an alias or with parameters makes one new version.
  The upload route's body guard grows to `max(EAP_KB_MAX_DOCUMENT_BYTES, ceil(EAP_KB_MAX_BINARY_BYTES
  × 4/3) + 64 KiB)` (about 33.4 MiB by default) for base64 PDFs only: a body that streams past
  `EAP_KB_MAX_DOCUMENT_BYTES` is refused there (413, the text cap's message) unless its first
  `EAP_KB_MAX_DOCUMENT_BYTES` hold the `content_base64` key, so a text upload is never buffered
  past its cap.
  `EAP_KB_BINARY_UPLOAD_CONCURRENCY` (default 4) bounds the binary uploads one API process decodes
  at once.
- **Changed 422 text for HTML that cannot be extracted.** The detail used to be
  `document extraction failed: <reason>`; it is now the fixed message plus the code and reason,
  e.g. `The document could not be extracted. (extract_failed: too_many_attributes)`. Clients
  matching the old text must switch to the new one (the status code is unchanged).

### RAG P1.A3 extraction sandbox (deploy note)

- **Image dependencies.** The worker image needs `packages/knowledge`'s parser dependencies
  (docutils, pypdf, cryptography for encrypted PDFs, PyYAML): `uv sync --all-packages` installs
  them. The sandbox child runs `sys.executable`, so it must be the worker's own venv interpreter.
- Worker-extracted documents (rst, PDF, YAML, JSON, Doxygen Markdown) are parsed in a child process,
  `python -I -B -m eap_knowledge.sandbox` (`eap_worker/extract_sandbox.py`): empty environment
  (`PATH=/usr/bin:/bin`, `LANG=C.UTF-8`); the child sets its own limits before reading the payload:
  `RLIMIT_CPU` = `EAP_KB_EXTRACT_CPU_SECONDS`, `RLIMIT_AS` = `EAP_KB_EXTRACT_MEMORY_MB` (Linux only),
  `RLIMIT_FSIZE` 0 (no file can grow), 32 open files; wall timeout 2 x CPU; at most
  `EAP_KB_EXTRACT_CONCURRENCY` children per worker process; 64 MiB of output.
- **Tests on macOS skip the `RLIMIT_AS` case.** `worker_tests/test_extract_sandbox.py`'s memory
  limit test runs only on Linux (macOS has no working `RLIMIT_AS`), so `bash scripts/test.sh` on a
  macOS dev machine reports one skip. A "green with no skips" claim needs a Linux run (CI or a
  Linux container).
- An audit hook in the child refuses sockets and every resolver call (`getaddrinfo`,
  `gethostbyname`, `gethostbyaddr`, `getnameinfo`), process starts (including
  `_posixsubprocess.fork_exec`, which has no audit event: it is replaced and cannot be reloaded),
  signals (`os.kill`), native loaders (`ctypes`, `sqlite3` and `load_extension`), opening any file
  for writing, creating or truncating, and file-system changes (remove, rename, mkdir, rmdir,
  symlink, link, chmod, truncate, utime, `shutil.*`; `mkfifo` and `mknod` are removed). This
  is in-interpreter defence in depth, NOT OS isolation: native parser code could bypass it. It is
  enough for part 1's pure-Python parsers (pypdf, docutils, PyYAML); before Pillow or pypdfium2
  land (part 2), run the worker with OS-level network isolation (see the RAG P1 plan, P1.B1).
- The step is `eap.kb_extract_chunk`, in `eap.kb_chunk`'s slot, only for runs whose input has
  `embed_split: true` and whose document is worker-extracted (recorded in `eap.start_ingest`'s
  output as `extractor`). Runs enqueued before the deploy, Markdown/HTML/text documents and reindex
  keep their exact step layout. **Drain and do not mix worker versions** (as for P1.C5 above):
  an old worker given a flagged run records `eap.kb_chunk` and the new API's PDF/rst/YAML/JSON
  documents fail there (`extraction_failed`), and a new worker could not replay that record. Stop
  the old workers, drain, then switch the API and workers together.
- A failed extraction ends the run `extraction_failed`; the document's error is
  `extraction_failed: <fixed message>` and `run_failed` carries `extraction_code`
  (`document_encrypted`, `extract_limit`, `extract_timeout`, ...).
- **Search tester writes (P1.C4 follow-up).** No new step: a `knowledge.search` tool run's
  `tool:tool_run:result` and `end` events and its `eap.finish_run` take FOR SHARE locks on the
  knowledge base and the hits' documents in their own transaction and leave out deleted documents'
  hits; a deleted knowledge base ends the run `failed` (`knowledge_base_deleted`, no content).
  Ordinary tool runs are unchanged.

### Fair ingest queue (RAG P1 follow-up, deploy note)

- **New queue `eap-kb-ingest-fair`, partitioned by tenant and knowledge base.** The API now
  enqueues every `eap.kb_ingest` (ingest, re-extract, reindex) there with the partition key
  `{tenant_id}:{knowledge_base_id}` (`eap_schemas.knowledge.kb_ingest_partition_key`). The worker
  registers it with `worker_concurrency` and `partition_worker_concurrency` both set to
  `EAP_KB_INGEST_CONCURRENCY`: one knowledge base alone still uses every slot, but each poll visits
  the partitions with queued runs in random order, so an upload into one knowledge base gets the
  next free slot about half the time even behind a bulk import of hundreds into another (before,
  one FIFO line made it wait for the whole import).
- **Why a new name.** A DBOS queue is either partitioned or not, and a partitioned queue never
  dequeues a workflow without a partition key. Runs the old API enqueued on `eap-kb-ingest` carry
  none, so the old queue stays registered, unpartitioned, with the same per-worker cap, and its runs
  still run. Nothing new is enqueued there.
- **Every worker polls every queue in the database.** DBOS 3.5 queues are rows in the system
  database (`register_queue` upserts one), and each worker's queue thread starts a poller for
  every queue row of the application, registered by it or not (the worker never calls
  `listen_queues`). So once one new worker has registered `eap-kb-ingest-fair`, an OLD worker
  (main's code) dequeues from it too, with the partition limits read from the row, as long as it
  has the same `EAP_APP_VERSION` (dequeue matches the workflow's application version). Workers keep
  polling `eap-kb-ingest` for as long as its row exists, even after the code stops registering it.
- **Mixed versions.** Because of the above, an old worker can pick up a new API's run from the fair
  queue. Its `eap.kb_ingest` lacks P1 extraction, so rst/PDF/YAML/JSON documents would fail there
  (`extraction_failed`) and its step records could not be replayed by a new worker: the same rule
  as the P1.A3 note above, **do not mix worker versions**. Deploy order: stop the old workers,
  start the new ones (they register both queues), then switch the API. While old runs drain, a
  worker can run up to `EAP_KB_INGEST_CONCURRENCY` from each of the two queues (twice the cap on
  the embedding provider); drain `eap-kb-ingest` first (no `eap.kb_ingest` ENQUEUED or PENDING on
  it) if the provider cannot take that. Nothing new is enqueued on it, so once empty it stays empty.
- **Removing the legacy queue later.** Deleting the `register_queue` call is not enough: the row
  stays and every worker keeps polling it. Remove it only when ALL of these hold: no API older
  than this release is running (none can enqueue there); no `eap.kb_ingest` workflow on
  `eap-kb-ingest` is ENQUEUED or PENDING (`DBOS.list_workflows(queue_name="eap-kb-ingest",
  status=["ENQUEUED", "PENDING"])` is empty; delete_queue makes such workflows unrecoverable);
  and every running worker is a release that no longer calls `register_queue("eap-kb-ingest")`
  (otherwise its next start re-creates the row). Then delete the row once, from any process
  against the system database: `DBOSClient(system_database_url=..., dbos_system_schema=...).delete_queue("eap-kb-ingest")`
  (or `DBOS.delete_queue("eap-kb-ingest")` inside a launched worker). Pollers stop within about a
  second (a queue thread exits when its row is gone).
- No step, input or event changes: replay of any run is unaffected.

### Agent capabilities milestone (AC, 2026-11)

Deploy the API and the worker together, in this order:

1. **Drain in-flight runs, then stop every old worker.** Stop new runs (or stop the API), wait until
   no run is `queued` or `running`, then stop the old workers. Structured output (AC.4), limits
   and fallback (AC.5) and tool approvals (AC.6) add durable steps to the agent loop, but only for
   specs that use them; specs without the new fields keep their exact step layout (pinned by
   `worker_tests/test_step_layout_ac.py` and `tests/recovery/test_ac_compat.py`, which replays old
   checkpoints on this build). Draining is therefore a precaution, not a known replay break. An old
   worker given a new spec fails closed: `AgentSpec` forbids unknown keys, so it never runs a gated
   tool unapproved. AC.4 and AC.9 ship in one deploy. **Eval runs must be drained** (no run of
   kind `eval` `queued` or `running`, no `eap.eval_run` workflow PENDING or ENQUEUED): the eval
   step layout gained a step before every batch (`eap.eval_agent_archived`, then
   `eap.eval_stop_cases` when the agent was archived; see `eap_worker/eval_run.py`), so an eval run
   started by a worker built from de38a5d or earlier would replay a different step name at a
   recorded function id on this one.
2. **Migrate only after the old workers have stopped:** `0014_approvals`, then `0015_evals`, before
   the new API or worker starts. 0014 backfills the `pending_approvals` inbox from the workflow
   `step_waiting` events open at migration time. An old worker still running after the migration
   writes `step_waiting` without an inbox row, so that approval never shows in `GET /approvals` or
   the sidebar badge (deciding it by id still works). 0014 creates its table with foreign keys to
   `runs`, which holds a SHARE ROW EXCLUSIVE lock on `runs` through the backfill's scan of
   `execution_events` (no index on `type` alone): on a large event table, `runs` writes wait for
   the whole scan, which is harmless while drained. 0015's downgrade deletes every eval suite,
   case, result and eval run, and detaches the eval runs' child agent runs (they stay as
   standalone runs).
3. **Install the new dependency:** `pydantic-evals==2.67.0` (worker), with
   `uv sync --all-packages --frozen`.
4. **Start the new workers, then the new API.** `eap.eval_run` is a new workflow on the
   `eap-agent-runs` queue. An old worker that claims one fails with
   `DBOSWorkflowFunctionNotFoundError`, which is not dead-lettered: the run stays `queued` forever.
   So every worker must run this version before any API accepts `POST /agents/{id}/evals/runs`
   (as for `eap-memory-observe` in the RM notes above).

Operating notes:

- **Approvals.** A gated tool call waits up to the agent's `approvals.timeout_hours` (default 24, at
  most 168) hours; an hour is `EAP_WORKFLOW_HOUR_SECONDS` (default 3600 s, so 24 h by default), the
  same knob as workflow approval steps. Decisions are woken through `tool_approval:{run_id}` and also
  re-read every `EAP_APPROVAL_POLL_SECONDS` (default 3600 s) as a backstop for a lost wake-up. Both
  knobs are recorded by `eap.start_run`, so changing them never affects a run already started.
- **Judge models must be allowed.** An eval's `llm_judge` model is checked against
  `EAP_ALLOWED_MODELS` by the API when an eval run starts (refused there) and again by the
  worker's resolver at call time: a judge model missing from the WORKER's allowlist makes each of
  its judge calls an `evaluator_failures` entry. Keep the API's and the workers' lists in step.
- **Eval concurrency.** One eval run drives up to `max_concurrency` (default 4, at most 8) child
  agent runs at once, in-process inside the `eap.eval_run` workflow, outside the
  run queue's concurrency limits. Size workers (and the model provider's rate limits)
  for that on top of the queue's own runs.
- **Cost caps need real prices.** The shipped `config/model-prices.json` prices `litellm:*` (and
  `test:*`) at 0, so `limits.max_cost_usd` never trips with it: publishing warns
  (`cost_cap_unpriced_model`, which covers zero-priced models), but the run is not capped. Point
  `EAP_MODEL_PRICES_FILE` at a file with the provider's real prices before relying on cost caps.

### AG-UI milestone (AGUI, 2026-11)

Deploy the API and the worker together, in this order:

1. **Drain first.** Stop new runs (or stop the API) and wait until no run is `queued` or
   `running`.
   - `0016_ag_ui` adds a per-root commit order: every event append locks the ROOT run's row, then
     the child's, and stamps `execution_events.root_order` from a counter on the root row
     (`runs.event_order_next`). AG-UI workflow streams and their run boundaries are built on that
     order.
   - An old-code worker still appending after the migration has its rows stamped by the insert
     trigger `trg_execution_events_root_order`, so the order stays correct. But it takes the
     root lock after the child's, the reverse of new code, so an old and a new writer on one
     workflow tree can deadlock. Postgres aborts one and the DBOS step retries; drain rather
     than rely on that.
   - Client tools (AGUI.7) also change a turn's step layout for specs that declare them.
2. **Migrate:** `uv run alembic -c packages/db/alembic.ini upgrade head` applies `0016_ag_ui` and
   `0017_api_keys`.
   - 0016 takes `conversations`, then `runs`, then `execution_events`, the order the running code
     uses, with `lock_timeout` 5 s.
   - Its column adds are catalog-only.
   - `ix_execution_events_run_root_order` is built with a plain CREATE INDEX while ACCESS
     EXCLUSIVE is held. CONCURRENTLY cannot run inside the migration's transaction. The index
     itself is empty (partial on `root_order IS NOT NULL`, and every existing row is NULL), but
     the build scans all of `execution_events`, and appends wait for that scan. On a large table,
     migrate in a quiet window, which the drain already gives you.
   - Rows from before 0016 keep a NULL `root_order` and are read first, in (ts, run_id, seq)
     order.
3. **Configure the API** (all optional, defaults in code; see `.dev.env.example`):
   - `EAP_AUTH_MODE`: `dev` (the dev bearer on every route plus API keys on `/api/v1/ag-ui/*`) or
     `api_key` (tenant API keys on `/api/v1/ag-ui/*` are the only credential; every other route
     is 401 and the OpenAPI docs are off). Any other value, unset included, refuses to start.
   - `EAP_AGUI_CORS_ORIGINS`: extra browser origins for `/api/v1/ag-ui/*` only
     (comma-separated, `*` refused, default none). Server-side callers need no entry.
   - `EAP_AGUI_MAX_BODY_BYTES`: the AG-UI request body cap (default 2 MiB).
   - `EAP_AGUI_PREVIOUS_TURN_WAIT_S`: how long a new turn waits for the thread's previous turn
     (default 120 s).
4. **Deploy the workers, then the API.**
5. **API keys for an `api_key` deployment.**
   - The key management routes (`/api/v1/api-keys`) take the dev bearer, so they work only in
     `dev` mode.
   - Create keys with a separate dev-mode API process on the same database. The dev bearer is
     forgeable (anyone who can reach that process can act as any tenant), so bind it to loopback
     (or a private admin network), run it only while you create or revoke keys, and stop it
     afterwards. Never expose it.
   - A key's plaintext is shown once, at creation. Revocation takes effect on the next request,
     and an open stream ends within 60 s.

Operational notes:
- **Throughput:** one tree (a workflow run and its agent steps; an eval run and its cases) now
  appends one transaction at a time.
  - Measured locally: about 110–220 appends/s per tree, against 400–475 before. Different roots
    do not contend; kb_ingest, memory and conversation runs are roots.
  - Never hold a child run's append transaction open across slow work.
- **Autovacuum:** each append also UPDATEs its root's `runs` row (`event_order_next`), so busy
  trees add row versions to `runs`. They can be HOT updates (the column is not indexed), but watch
  `runs` bloat and autovacuum on high-traffic deployments.
