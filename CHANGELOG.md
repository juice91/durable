# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html); see `docs/releasing.md`.

## [Unreleased]

## [0.10.3] - 2026-12-26

### Security

- **deps:** Domutils 4.1 in the website
- **deps:** Upgrade pypdf to 7.2.x

### Infrastructure

- **site:** Move the docs analytics beacon to its new site

## [0.10.2] - 2026-12-25

### Fixes

- **mcp-runtime:** The sweep stops a workload left running for a stopped server

### Security

- **architect:** Publishing from the Architect page grants and asks for approval like any other publish

### Documentation

- **comparison:** Say what each limit buys; the core will not change rapidly

### Infrastructure

- **release:** The version bump covers every workspace member

## [0.10.1] - 2026-12-22

### Security

- **deps:** Upgrade docutils to 0.23.1 (CVE-2026-144963, CVE-2026-144966)

### Infrastructure

- **security:** Mark the test-only parse5 advisory as known until 2027-01-22

## [0.10.0] - 2026-12-22

### Features

- **evals:** Run each case several times (trials), with flaky cases and a range for the pass rate
- **architect:** Search the platform's own documentation
- **studio:** Hide the Apps and Connected accounts settings until agents can use connected accounts
- **studio:** Replace a secret's value from its row, and move Add secret to the top
- **agents:** Declare the secrets an agent uses; publishing grants them
- **studio:** One list design, with a search box on lists that load in full
- **connections:** Service definitions and the ways a service authenticates
- **iam:** Agents and workflows can be granted a connection
- **connections:** Services on connections, and their secrets cannot be deleted
- **connections:** Test a connection before saving it, and see who uses it
- **http:** Call a service through a connection
- **studio:** Set up a service in one place
- **knowledge:** Move document originals to the blob store on request
- **workflows:** kb.originals.move, a step that moves document originals to the blob store

### Fixes

- **mcp-runtime:** Give MCP server containers a writable home directory
- **kb-sources:** Store one datasheet once, for every part number that shares it
- **api:** Studio's link to the Connections page
- **mcp-runtime:** Report a server running only when its proxy rollout is finished
- **mcp-runtime:** Read pods through the real Kubernetes client
- **mcp-runtime:** Stop the server's own pod on an idle stop

### Security

- **worker:** Mask a run's secrets in every tool result

### Documentation

- **evals:** Read a run with trials
- **connected-accounts:** Studio hides the tabs for now
- **mcp-servers:** Where a managed server can write, and HOME=/tmp
- **connections:** How to connect a service; end-to-end test
- **knowledge:** Two corrections to the originals page

## [0.9.1] - 2026-12-15

### Fixes

- **deploy:** Empty backup files before deleting them
- **studio:** Connected accounts calls go to /api/v1
- **studio:** Settings group titles look like headings, not links

### Documentation

- **evals:** How to read an eval run

## [0.9.0] - 2026-12-15

### Features

- **tools:** List the Bluesky post formatter under an integration
- **mcp-control:** Give the approval card's link to connected chat products
- **mcp-control:** Approval card in ChatGPT and Claude
- **demo:** Show what Durable does with no model key
- **mcp-control:** Let a connected chat product change schedules through the Architect
- **knowledge:** Use the vector index for large knowledge bases and exact search for small ones
- **architect:** Set an agent's structured output mode
- **workflow-import:** Warn when a write keeps "continue on error"

### Fixes

- **approvals:** Connecting an MCP server through the Architect needs an interactive person
- **mcp-control:** A connected chat product's Architect can start a workflow after approval
- **architect:** From a chat connection, MCP server changes are sent to Studio
- **http:** A write whose answer is lost ends the run needs_attention
- **worker:** A child run with an unknown outcome is not called again by its parent
- **studio:** A published workflow with an MCP tool step shows no false unpublished changes
- **runs:** Show a child run that needs attention instead of guessing at the parent's end
- **runs:** A cancelled run starts no new side effect
- **run-store:** One lock order for cancel and event appends

### Security

- **deps:** Close open advisories; docs: describe the public CI truthfully

### Documentation

- site: sitemap, robots.txt and Cloudflare Web Analytics
- Add a comparison page, show the release on the website, correct durability claims

### Infrastructure

- Run fork pull requests on hosted runners; skip upgrade tests only without their commit
- Remove old image versions after a successful rollout

## [0.8.0] - 2026-12-10

### Features

- **ag-ui:** Append messages to a thread without running the agent
- **agent-workflows:** workflows__publish can publish the workflow's draft agents behind the approval card
- **approvals:** Bind publish cards to the draft they showed; secret cards say when they replace
- **operations:** Card contracts and the proposal store
- **operations:** registry, find, assess and result, with run.cancel
- **approvals:** Approving an operation card
- **operations:** agent.publish
- **operations:** workflow.archive and architect.set_up
- **operations:** The operations.propose tool, gated behind its card
- **operations:** Proposal hints in the hand-off report and the Bot's facts
- **studio:** Draw operation cards in the inbox and chat
- **operations:** Input fields, person-only tier 3 and the refusals that keep a value out of every record
- **studio:** Scorers as a step of the agent editor
- **worker:** A card's expiry is the call's deadline
- **operations:** secret.set_tags and secret.delete
- **operations:** webhook.enable and webhook.update
- **operations:** mcp_server.connect and mcp_server.install
- **operations:** kb.document_upload
- **studio:** Draw the input fields of an operation card
- **supervision:** A Bot is told about input cards

### Fixes

- **studio:** operations.propose is not read-only

### Documentation

- Operations as cards phase 2, input cards and the Scorers step

### Infrastructure

- Allow the operations.propose tool

## [0.7.0] - 2026-12-08

### Features

- **studio:** The Architect form groups its tools, shows generic ones first and offers only what an agent can use
- **studio:** Publishing a workflow can publish its unpublished agents; agent Publish on every tab
- **worker:** http.request_unsafe, an HTTP tool for operator-listed internal hosts
- **architect:** No typed confirmations; gated actions go straight to their card; choices are buttons
- **studio:** Open an Architect-made workflow in the Workflow form to edit its draft
- **architect:** Run a workflow from the chat, with its approval cards there
- **studio:** Generic OIDC sign-in mode; zitadel stays as a preset
- **studio:** Explain approvals that would fail and turns waiting on a person
- **iam:** Transactional outbox guarantees resource links
- **memory:** Shared memory stores for agents
- **worker:** Workflow history retention and scrub on forget
- **studio:** Shared memory stores pages and agent attachment
- **memory:** read-only shared memory for external agents over MCP
- **studio:** Search tester for shared memory stores
- **workflows:** Deterministic MCP tool step
- **worker:** json.query root() reaches the whole data from inside a filter
- **worker:** Supervision facts block for every agent with workflows.manage
- **studio:** Test suites live at /test-suites; /datasets redirects
- **architect:** Resolve Studio links, look up test suites, never conclude from a failed search
- **api:** OAuth for the MCP control endpoint with the architect scope
- **studio:** MCP OAuth connections and client admin screens
- **architect:** read-modify-write for atproto records; warn on a bare putRecord
- **studio:** Grouped Settings navigation instead of an overflowing tab row
- **mcp:** An OAuth connection with the `architect` scope can read the workspace
- **mcp:** run.list and run.events to diagnose runs over MCP
- **mcp-oauth:** Edit or delete a registered OAuth client: name, redirect URIs and scopes

### Fixes

- **deps:** cross-spawn and ws advisories in the pnpm lockfiles
- **images:** No bundled npm in the Studio runtime image
- A Linux FIFO test and CodeQL findings
- **runs:** A recorded run whose hand-off to DBOS was lost is started, not closed
- **iam:** Agent and workflow grants are enforced by default under the openfga policy
- **worker:** A run that fails with a side effect still reserved needs attention
- **studio:** A loopback page never uses the dev bearer when a sign-in mode is configured
- **architect:** A hand-off to the Architect drafts the agents a fix needs
- **architect:** No approval card for a call that would be refused; save warns about model settings
- **iam:** Link resources the worker creates in OpenFGA; run the link reconcile hourly
- **studio:** Keep the app frame from scrolling with the document
- **run-store:** Fill semantic recall exactly when the shared HNSW index under-fills
- **pricing:** A paid model behind the LiteLLM gateway can have its own price: an exact `litellm:<alias>` entry in the price file overrides the free `litellm:*` default
- **ag-ui:** Refuse new input while an agent turn waits for an approval
- **mcp-oauth:** "Approve in this browser" returns to the app
- **mcp:** Mask secrets in workflow.run.result and the run report
- **mcp:** Mask secrets in every answer an OAuth client can read

### Documentation

- Connect ChatGPT and Claude to the MCP endpoint over OAuth

### Infrastructure

- The platform's namespace is a parameter, so a second instance can run in the same cluster
- Pin the OpenFGA model with the memory_store type

## [0.6.0] - 2026-12-02

### Features

- **site:** Durable landing page and documentation site for GitHub Pages
- **workflows:** Durable sleep step (duration and until)
- **evals:** Live LLM-judge scorers on agent runs
- **workflows:** sub-workflow step
- **workflows:** Configurable deadlines and timeout handling
- **agents:** Workflows as tools
- **worker:** Take over runs of a worker that is gone
- **api:** Shared rate limits across API processes
- **worker:** per-worker cap and tenant-fair partitions on the run queue
- **deploy:** Explicit pools and PgBouncer
- **deploy:** pause-and-resume deploys with a workflow-layout fingerprint
- **runs:** Run subscriptions that wake an agent when a run finishes
- **ag-ui:** Accept the standard context on agent runs
- **agents:** Supervision settings and workflow management tools for any agent
- **deploy:** Versioned workers for incompatible releases
- **studio:** Clearer agent tools step
- **studio:** MCP tool badges from tool annotations
- **agents:** Send messages to background child runs
- **config:** One settings registry with startup validation and tiered docs
- **agents:** ask_parent and reply_to_child with a person as fallback
- **agents:** Report a background child's end to its parent
- **studio:** Background children in the run view
- **knowledge:** Image embeddings for knowledge base PDFs
- **agents:** Agents can be marked as Bots
- **models:** Know which models call tools, and warn when an agent's tools cannot be used
- **accounts:** Connected accounts core (P1)
- **knowledge:** Image settings in Studio and MCP control
- **architect:** Workflow format step kinds and todo (P1)
- **attachments:** Every agent can read a PDF
- **templates:** built-in workflow templates, wave 1
- **import:** n8n and Dify converters
- **import:** Import surfaces
- **models:** Image input known by a probe, not assumed
- **secrets:** Tags and where a secret is used
- **import:** Confirm secrets and e-mail inputs in the preview
- **architect:** The Architect configures MCP servers behind a person's approval
- **supervision:** Failure details for Bots
- **supervision:** Bots hand workflow problems to the Architect
- **import:** The Architect resolves an import's open items

### Fixes

- Public security-scan findings in the compose init and local-admin tests
- **iam:** last-admin check holds across API replicas
- **iam-zitadel:** Inactive grants and users carry no roles
- **tools:** http.request redacts secrets on every response path
- **worker:** Runs without a grant set cannot use secrets under enforcement
- One error class in Studio, one run-kind list, real step events in platform reads
- **iam:** API keys are evaluated by policy and approvals go through one service
- **tools:** No secret values in request logs or numeric echoes
- One run-kind list in platform reads; stream refusals are reported
- **ag-ui:** signed-in users get no developer-only run options
- **api:** Run options need edit on every entry point
- **architect:** System context loads again
- **models:** Model requests are bounded
- **runs:** Agent turns can be stopped
- **architect:** Capability listing arrives whole, in pages
- **studio:** Knowledge image results use theme tokens
- **mcp-runtime:** One masking rule for server flags and logs
- **architect:** Saving a draft keeps the agent's Bot and supervision settings
- **worker:** Runs survive transient database errors and stranded runs are reconciled
- **runs:** Derived run ids cannot be claimed in advance
- **deploy:** Each backup dump uses its own database password
- **example:** The demo key can answer its own approvals
- code-scanning findings
- code-scanning findings in the connected-accounts code
- **studio:** Seven interface inaccuracies found while writing the docs
- **connected-accounts:** Report a non-string token error field as an OAuthError
- **knowledge:** Show and enforce the upload caps in force
- **kb-sources:** Apply the configured document caps to source syncs
- **sql:** Build text() statements from constructs and bound values
- **hashing:** Declare identifier digests as non-security use
- **api:** API docs are served only in dev mode, and the API keys page drops a stale dev-only notice

### Security

- **deps:** Fix security alerts (npm)

### Documentation

- Connected accounts (per-person OAuth for MCP servers)
- Workflow import and a workflow pattern knowledge base

### Infrastructure

- Nightly suites fit in the job timeout
- Run Studio guard tests on every PR
- Consistent backups and a quiesced restore
- Declare the image embedding model
- **iam:** ZITADEL may reach external identity providers

## [0.5.0] - 2026-11-27

### Features

- **iam-zitadel:** The bootstrap creates the Cloudflare Access app only on request
  - Pass `--cloudflare-access <team>` to the bootstrap to create or repair the Cloudflare Access application; without it the bootstrap leaves an existing application as it is. Breaking: `--access-team`, its default team and the CLI's `EAP_CF_ACCESS_TEAM_DOMAIN` fallback are gone, and `--rotate-access-secret` now needs `--cloudflare-access`.
- **iam:** Built-in admin account for deployments without ZITADEL
  - One admin account (username and password), created on a first-run setup page with a one-time setup code. The deploy scripts generate the sign-in signing key for each installation; no key is shipped. Studio uses `EAP_STUDIO_AUTH=local`; for several users or roles, use ZITADEL. See `docs/admin-account.md`.
  - Breaking: Studio no longer falls back to the `access` sign-in mode when `EAP_STUDIO_AUTH` is unset or unknown; a deployment behind Cloudflare Access must set `EAP_STUDIO_AUTH=access`.
- **deploy:** Docker Compose quick start
  - Run `docker compose up -d --wait`, then `docker compose exec api setup-link`, and open the printed link to create the admin account. See `docs/quickstart-compose.md`.

## [0.4.0] - 2026-11-26

### Features

- **webhooks:** Inbound webhooks — an HMAC-verified webhook starts a run
  - `POST /api/v1/hooks/{trigger_id}` accepts an HMAC-signed delivery (GitHub, Standard Webhooks or a custom preset), deduplicates it and starts exactly one run of the trigger's workflow. Triggers are created disabled and enabled by a person (Studio > Webhooks); API, MCP tools (`webhook.*`) and the Architect can prepare them. See `docs/webhooks.md`.
- **studio:** Personal API keys on the Profile page
- **studio:** Workflow draft notice, diff and confirmed publish
- **iam:** per-resource authorization for agents, workflows, runs and schedules
- **iam:** per-resource authorization for the data plane, observability, evals and admin
- **iam:** agent-bound grants for MCP servers and secrets (model, API, worker gates, migration CLI, Studio)
- **iam:** OpenFGA policy deployment wiring and the switch runbook
  - The shipped ConfigMap keeps the `openaccess` policy: every signed-in user is an admin, which suits a trial only. To enforce roles (admin, editor, viewer) and per-resource grants, run your own OpenFGA server, bootstrap the store and model (`python -m eap_iam_openfga.bootstrap`), set `EAP_OPENFGA_STORE_ID` and `EAP_OPENFGA_MODEL_ID`, then set `EAP_IAM_POLICY=openfga`. See `docs/iam.md`, "Switching to OpenFGA".
- **iam:** Studio Access tabs, access and explain API, role grants
- **studio:** Rename Experiments to Test runs
- **studio:** Hide controls a role cannot use and explain refusals
- **iam:** Drop cfaccess, organisation-scoped roles, scoped ZITADEL keys, no self-registration
- **iam:** Viewers can use the Architect with read-only tools
- **external:** External agents foundations — external clients, run scope, workflow exports
  - Adds no route by itself; the run-only MCP server and the A2A server below are the routes. Adds external clients, API keys with the `run` scope, workflow exports that a person enables (Studio > External access), the rules of an external run (idempotency, quotas, ownership, states, deadlines) and the `eap.external_run_sweep` worker schedule. Migration `0043_external_access`; the OpenFGA model gains `can_manage_external_access` and `can_read_external_access` (bootstrap it and update the pinned model id). See `docs/external-access.md`.
- **external:** Run-only MCP server for external agents
  - `POST /api/v1/external/mcp`, a second MCP server for `run` keys only (one `run_<export>` tool per export plus `runs.get`, `runs.wait`, `runs.list`, `runs.cancel`, `exports.list`; no approval or answer tool), with rate, concurrency and body limits. Off unless `EAP_EXTERNAL_ACCESS_ENABLED=true`. See `docs/external-access.md` (operator setup, Claude Code and Codex snippets).
- **external:** A2A server for external agents (read and run)
  - A2A server for external agents under `/api/v1/external/a2a/{endpoint_id}`: A2A 1.0 JSON-RPC send, get, list and cancel for `run` keys, and per-tenant Agent Cards (the public card lists no workflows). Off unless `EAP_EXTERNAL_ACCESS_ENABLED=true`. See `docs/external-access.md`.

### Fixes

- **studio:** Workflow step details open on the right and stay visible
- **iam-openfga:** Encode subjects so zitadel:<sub> is a valid OpenFGA id
- **deploy:** Restore the previous release when a migration fails, and keep backups out of deploys

### Documentation

- **tools:** workflow.history rate-cap example

## [0.3.0] - 2026-11-24

### Features

- Resolve nested $ref/$template markers; check tool inputs at publish
- **architect:** SystemContextProvider and provenance (phase C)
- IAM P1: eap-iam-zitadel plug-in, Studio OIDC login, Members
- **studio:** Account menu and profile page
- **iam:** Personal API keys (backend)
- **iam:** eap-iam-openfga policy plug-in, model, reconcile and backfill (P2a)

### Fixes

- **iam-zitadel:** Bootstrap idempotent against omitted default enums
- **iam:** ZITADEL uses the v1 login UI on a fresh instance
- **worker:** Undefined list_runs_with_previews breaks the Architect; pyflakes CI gate

### Documentation

- AGENTS.md for coding agents
- **agents:** long-running commands and agent-neutral trailers

### Infrastructure

- Studio signs in through ZITADEL

## [0.2.0] - 2026-11-23

### Features

- Studio parity round 2: schedules, step-by-step, processor phases, workflow experiments, spans
- Attachments round 2: object storage (R2), API-key uploads, unsent expiry, capabilities from discovery
- MCP local runtime: catalog mirror, ToolHive operator runtime, managed servers, Studio browse and run
- Architect: built-in agent that drafts and publishes agents and workflows with approval
- **deploy:** Direct Anthropic provider key for the API and worker
- Secret input: agents request credentials through a masked approval card; refs resolve at use, ToolHive-integrated
- **studio:** The Architect page's New button offers an agent or a workflow
- **deploy:** Allow Anthropic models on deploy-host alongside the gateway
- Architect: ranked default model, PUT /architect/model, page selector and readable drafter failures
- MCP catalog: ToolHive registry as a second source, with network permissions honoured
- Knowledge-base source sync: generic connections, sources, structured store, resumable DBOS sync; Acme Semiconductor adapter
- **api,studio:** The Agents list shows one Architect; the drafters are system helpers
- **studio:** MCP page — catalog first, remote servers second
- **studio:** Settings as tabs
- **workflow:** A tool step's error result fails the run with its stable code
- Knowledge-base sources: GitHub repository documents adapter (second provider)
- **deploy:** Allow the general tools clock.now and secrets.request for tenant agents
- PydanticOS controlled through MCP: /api/v1/mcp with 36 functional tools, resources, scopes and a connect snippet
- **tools:** http.request general HTTPS tool, $template step inputs, Bluesky post example workflow
- **tools:** feed.parse, json.query, text.check; the Architect can compose collect-to-publish workflows
- **models:** Anthropic model discovery via /v1/models; the Architect's default prefers claude-sonnet-5-5
- Archive and unarchive any workflow from the API, Studio and MCP
- **evals:** Regex evaluator and reusable regex scorer take negate and field
- **architect:** read-only platform.* tools so the Architect can answer questions about the tenant
- **evals:** AI-suggested rules for agents and workflows, one click to add as scorer or suite evaluator; scorer and eval tools over MCP
- **studio:** The evaluation pages call them test suites, not datasets
- **observability:** External OpenTelemetry traces over OTLP/HTTP with tenant API keys
- **kb-sources:** Adapters are entry-point plug-ins; the Acme adapter is its own workspace member; Studio lists providers from the API
- Optimistic concurrency — revision, ETag and If-Match on definition-class resources
- **tools:** html.extract (pure HTML article and link extraction) and http.request body_from_url
- **tools:** http.request reducers — response_query, extract_html, parse_feed
- **architect:** Startup reconcile republishes the seeded agents when the seed text changes
- **workflows:** Tool steps may keep an error result and continue (on_error: continue)
- **studio:** The Approvals inbox updates live — new cards appear in place with a toast
- **tools:** html.extract links mode takes exclude_urls and exclude_terms
- **workflows:** A run can end as skipped (workflow.return outcome: skipped)
- **providers:** Cloudflare Workers AI through AI Gateway (provider id cloudflare)
- **studio:** Readable run view for branch-heavy workflows — case lists, Not reached, folded unreached steps
- **studio:** Every text content is selectable and copyable
- **html.extract:** Headline fallback for image-only card links
- **workflows:** AI explanation of a published workflow (AI 說明)
- **architect:** test-suite tools (create suite, add cases, attach scorer, start and read runs)
- **architect:** Discover and call the platform's control-plane tools (platform__list_capabilities, control__*)
- **http.request:** max_redirects follows redirects hop by hop under the same guards
- **studio:** The workflow Graph tab says what each step does and how
- **architect:** platform.get_workflow says what each step does; platform.get_run shows a run's input and output
- **clock.now:** Optional parts and offset_minutes
- **workflows:** Schedule input validation error code, and a publish warning for unguarded optional inputs
- Runs show when DBOS recovered them (Recovered badge, recovery_attempts, Metrics tile)
- KB sync crash-recovery demo script and docs; clock.sleep tool
- **studio:** Themed Select replaces native selects
- Agents as tools: a supervisor agent calls published agents as durable child runs
- text.check: opt-in verbatim_exempt rule
- Studio: pin the built-in Architect as the first Agents row
- IAM P0a: core interfaces and the apikey, devloopback, openaccess plug-ins (behaviour unchanged)
- KB: ingest source code (code-aware extraction); design KB includes durable's code
- **architect:** Capability registry, known gaps, read API and Architect tools (phase A)
- **architect:** Versioned system manifest and CI drift check (phase B)
- IAM P0b: eap-iam-cfaccess, the real actor everywhere, audit_log, Studio without the baked bearer
- atproto.richtext: Bluesky facets with correct UTF-8 byte offsets
- Studio: current user in the sidebar footer (badge, tooltip, rail avatar)

### Fixes

- **api:** Eval run double submit is idempotent under concurrency
- **deploy:** Install helm from the release tarball when Homebrew is not writable
- **deploy:** Give the API the LiteLLM key and egress to the gateway
- **worker:** built-in agents keep the Architect's tools under a deployment tool allowlist
- **mcp:** Install OCI catalog packages whose identifier carries the tag or digest
- **deploy:** kube-API port substitution matches kustomize output; API egress to managed MCP servers
- **architect, mcp:** Discover managed MCP tools; secret refs in MCP tool arguments resolve at the call
- **architect:** JSON-string specs, ranked default model and derived ids, repeated failing tool calls end readably
- **api:** fastmcp-slim[server] is a runtime dependency of the API
- **architect:** Gaps found while the Architect designed a real collect-to-publish workflow
- **deploy:** Wait for the ToolHive operator rollout, not for every labelled pod
- **deploy:** The drain ignores runs parked on a pending approval
- **kb-sources:** Acme listing uses the documented Page<Product> envelope; listing diagnostics when a page yields no items
- **deploy:** The drain ignores recoverable run kinds, can be skipped, and restores the API on failure
- **architect:** The seed reconciles built-in tool ids, on every call and at API startup
- **deploy:** The gate matches CI runs by workflow file path, not by name
- **studio,api:** The agents list shows the published model and flags unpublished draft changes
- **studio:** The secrets form keeps password managers out and leaves nothing typed after a save
- **studio,architect:** The Architect's created list shows names, hides archived items; kind-aware ids for CJK names
- **studio:** Register the Architect list's show-archived key under Data in this browser
- **studio:** Eval runs read "Test run: <target>", never "Agent: unknown"
- **studio:** knowledge-base source sync runs are labelled, never "Agent: unknown"
- **mcp:** Test starts an idle-stopped managed server; keep_warm; Studio says what happened
- **studio:** Label KB source sync runs in the trace view
- **studio:** Dropdowns accept mouse selection
- workflow.history: skip items a workflow's own recent runs rejected
- Architect step cap equals the platform's workflow cap (50)

### Security

- Fix vulnerable JS dependencies; let the workflow policy test accept the CLA workflow
- Fix fixable CRITICAL CVEs in the MCP runner images
- Secrets via External Secrets Operator (1Password) and k3s secrets encryption at rest

### Documentation

- **spike:** Architect spike result
- **kb-sources:** The framework names no provider secret; provider specifics move to a provider page
- **licence:** Apache-2.0 LICENSE and NOTICE, dependency licence tables, licence fields
- Deploy docs: generic public hostname
- Pluggable IAM design (interfaces in core, ZITADEL + OpenFGA plug-ins)
- **spec:** system-aware Architect (SystemContextProvider) design

### Infrastructure

- Skip docs-only heavy runs, cancel superseded runs, xdist, vitest shards, caches
- CI/CD speed round 2: heavy without the hosted wait, tree-hash deploy gate, 5 Studio shards, heavy on pull_request
- **heavy:** Remove the per-run Postgres container with its anonymous volume
- pull-request runs execute only the affected tests; main stays full; the deploy gate accepts only full runs
- Run the hosted CI on the Mac Studio runners when CI_RUNNER is set
- setup-python only on hosted runners; uv provisions Python on the Mac Studio
- pnpm/action-setup installs into the job's temp dir
- 25-minute timeout for python and deploy-checks on the shared Mac runners
- **k8s:** Project CLOUDFLARE_API_TOKEN into the api and worker pods
- Document the four self-hosted runners; 15 s vitest timeout under CI
- Cloudflare Tunnel connector for durable.example-org.ai, same-origin Studio API
- Deploy ZITADEL and OpenFGA in namespace iam (infrastructure only)
- Make optional 1Password fields truly optional (unblock deploys)
- Disable service links on ZITADEL and OpenFGA pods
- Fix k3s-secrets-encryption.sh: server port and status wait
- Stop Studio vitest shard timeouts: cap workers per CI shard

[Unreleased]: https://github.com/juice91/durable/compare/v0.10.3...HEAD
[0.10.3]: https://github.com/juice91/durable/compare/v0.9.1...v0.10.3
[0.9.1]: https://github.com/juice91/durable/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/juice91/durable/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/juice91/durable/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/juice91/durable/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/juice91/durable/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/juice91/durable/compare/v0.3.0...v0.5.0
[0.3.0]: https://github.com/juice91/durable/releases/tag/v0.3.0
