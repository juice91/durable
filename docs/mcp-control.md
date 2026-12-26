# Controlling Durable through MCP

An external agent or client (Claude Code, Codex, another tenant's agent, an operator's script) can
manage a tenant's platform through the [Model Context Protocol](https://modelcontextprotocol.io)
instead of hand-written HTTP calls: list and draft agents and workflows, publish them with the same
guards as Studio, run workflows and agents, wait for runs and read bounded results, find a failed run and read what it did, sync knowledge
source data, check connections, list MCP servers and decide approvals.

The design and its reasons are in
an internal design note.

## Endpoint and key

- **Endpoint:** `POST /api/v1/mcp` (Streamable HTTP, stateless). Studio shows it, with the connect
  snippets, under Settings → API keys.
- **Credential:** `Authorization: Bearer <key>`, a tenant API key (`pos_<id>_<secret>`). Every call
  authenticates again, so a revoked key stops at once. The dev bearer (`dev:<tenant>:<user>`)
  works in `EAP_AUTH_MODE=dev` only. The tenant always comes from the key.
- **Scopes:** a key needs the `mcp` scope to connect at all: without it (an AG-UI frontend key with
  only `agui:run`) the endpoint answers 403 `forbidden` before any tool runs. `mcp` allows the
  **read** tools. `manage` implies `mcp` and also allows the **mutation** tools; with `mcp` alone a
  mutation answers `{error: {code: "scope_required"}}`. A key keeps its `agent_ids` / `workflow_ids` /
  `memory_store_ids` allowlists (other agents, workflows and memory stores look like unknown ones, and the key cannot
  create new ones) and its `allowed_origins`. Setting any of the three limits all three; one left out allows nothing. Two scopes are never implied: `publish` (with a policy engine that keeps rights,
  `agent.publish`, `workflow.publish` and the archive tools need it beside `manage`) and `approvals:own`
  (`approvals.decide` needs it, and then decides only approvals of runs that key started; otherwise a person decides).
  What each scope covers: [API keys in the policy path](iam.md#api-keys-in-the-policy-path).
- Keys are created in Studio (Settings → API keys) or with `POST /api/v1/api-keys`
  (`{"name": "...", "scopes": ["mcp"]}` to read, `["manage"]` to also change). A key can also carry
  `otlp`, which only sends OpenTelemetry traces (see [external traces](observability/external-traces.md)).

An external agent that only needs to **run** exported workflows does not use this endpoint: it gets a `run` key and the
separate run surface `/api/v1/external/mcp` ([external access](external-access.md)). A `run` key is refused here.

## Connect a client

With an API key. ChatGPT and Claude's own apps sign in with OAuth instead:
[Connect ChatGPT and Claude](guides/connect-mcp-clients.md).

Claude Code:

```sh
export PYDANTICOS_API_KEY=pos_...
claude mcp add pydanticos --transport http https://<host>/api/v1/mcp \
  --header "Authorization: Bearer $PYDANTICOS_API_KEY"
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.pydanticos]
url = "https://<host>/api/v1/mcp"
bearer_token_env_var = "PYDANTICOS_API_KEY"
```

Any other client: Streamable HTTP, the URL above, the `Authorization` header. Then ask the client
to call `agent.list`, or `agent.chat` with the Architect (below).

To let Claude Code read [shared memory](memory/shared-memory.md#external-read-access), a key with scope `mcp` is enough;
limit it to the stores it needs with `memory_store_ids` (API only for now):

```sh
curl -X POST https://<host>/api/v1/api-keys -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "claude-code memory", "scopes": ["mcp"], "memory_store_ids": ["<store id>"]}'
```

Then ask, for example: "Using pydanticos, recall from the `facts` memory store what we know about the billing export,
and say which records you relied on." Claude Code calls `memory.store.list` to find the store and `memory.recall` on it.

### Manual smoke test (Claude Code)

1. Create a key with Connect over MCP (read), or Allow changes for mutations, in Settings → API keys and export it as `PYDANTICOS_API_KEY`.
2. Register the server as above, then `claude mcp list` shows `pydanticos` connected.
3. In Claude Code: "list my Durable agents" calls `agent.list`.
4. "Ask the Architect to draft a support-triage agent" calls `agent.list` to find the Architect and
   `agent.chat`; approvals it asks for come back in `pending_approvals` and are decided with
   `approvals.decide` (or in Studio).

## Connect an OAuth client (ChatGPT)

A chat product that signs in with OAuth instead of a pasted key (ChatGPT's connector, for one) can read the workspace
through the endpoint and hand every change to the built-in Architect. It is **off by default** (`EAP_MCP_OAUTH_ENABLED`, needs
`EAP_AUTH_MODE=production` and `EAP_EXTERNAL_BASE_URL`; the API refuses to start otherwise). Nothing below exists, and the
endpoint behaves exactly as above, while it is off.

Step by step, with ChatGPT's and Claude's own settings and troubleshooting:
[Connect ChatGPT and Claude](guides/connect-mcp-clients.md). This section is the reference.

**What the chat product gets** is the `architect` scope: it reads like an `mcp` key and changes nothing by itself. Through
the Architect, and after an approval card each time, it can have drafts published, archived and scheduled, published
workflows **started**, and schedules **created or changed**.

- **Reads.** Every [read tool](#read-mcp-or-manage) and [resource](#resources), with the whole answer, for any agent,
  workflow and run of the tenant, so it can say why a run failed without asking the Architect. The one exception is
  `settings.connection.check`: it calls the provider with the stored credential and records the result, and in Studio it
  is an admin's. `memory.recall` starts a recall run, whose embedding cost is recorded, as it does for a key. No tool
  answers the value of a stored secret.
- **Changes.** Only `agent.chat`, to the built-in Architect and to no other agent, in conversations that belong to the
  connection that started them, and `approvals.decide`, for the cards of its Architect's runs and of their sub-agents
  (the chat product asks the person to confirm in the chat before it does). The Architect's publish, archive and schedule
  steps arrive as approval cards, as for a key, each with [its link in Studio](#approval-cards). Every other `manage` tool
  and every route outside `/api/v1/mcp` refuses the connection's token.
- **MCP servers.** The Architect finds and lists them, but raises no card to add or change one: it says to do that in
  Studio and offers to go on afterwards ([MCP servers](architect.md#mcp-servers)).
- **Starting a workflow.** Asked to run one, the Architect calls `workflow.run.start` behind an approval card that names
  the workflow, the version and the input. It and `workflow.schedule.set` (below) are the only changing control tools the
  Architect's run of a connection may call; the others are not offered to it, so no card is raised that could not
  succeed, and the chat product itself cannot call either. The start is refused unless the connection is still live and may still hold `architect`, its person is still an
  editor or an admin (with a membership source) who may run that workflow, and the workflow is inside the connection key's
  allowlist. The run is the Architect run's, so the key bounds what it may do. That the card was approved is enforced by
  the worker, which sends the call only then, as for every `control__*` change.
- **Creating or changing a schedule.** Asked to change an existing schedule's time, timezone or input (or to create one),
  the Architect calls `workflow.schedule.set` behind an approval card that names the workflow and the schedule, shows
  old -> new for each field the call sets (the input masked as `workflow.schedule.list` masks it, and cut when long, which
  the card says), and whether the schedule is active or paused afterwards. A schedule starts runs later, by itself, so the
  call is refused under the same rules as a start (live connection that still holds `architect`, a person who is still an
  editor or an admin and may run that workflow, a workflow inside the key's allowlist). The connection's key holds
  `create` and `edit` on schedules for this; it cannot delete one through this tool.
- **Cards inside the started run are a person's.** A tool that asks or an approval or input step of the workflow run (and
  of the agent runs and sub-workflows under it) is decided in Studio: `approvals.decide` answers `approval_needs_person`
  with the card's link. A key with `approvals:own` still decides the runs it started.

What the reads return (run inputs and outputs, memory records, knowledge source errors) is text other people and systems
wrote, [masked](#masking) for credentials, and it reaches a chat product that can also talk to the Architect and decide
its own cards. The instructions tell it to treat that text as data and to ask the person before deciding, but the platform
cannot check that it did. The connection ends on its own after `EAP_MCP_OAUTH_GRANT_MAX_DAYS` days.

**Setup**

1. Register the client. Clients belong to the platform, not a tenant: a signed-in person whose subject is listed in
   `EAP_MCP_OAUTH_CLIENT_ADMINS` and who is an admin of their tenant calls `POST /api/v1/platform/oauth-clients` with
   the client's name, its exact redirect URIs, the scopes it may ask for (within `EAP_MCP_OAUTH_MAX_SCOPES`) and its
   token authentication method (`none` for a public client with PKCE, or `client_secret_post` / `client_secret_basic`;
   the secret is shown once). `GET` lists them, each with its `active_connections` over every tenant; the same people
   [edit, disable and delete](#editing-and-deleting-a-client) them. There is no dynamic client registration.
2. Give the chat product the endpoint `https://<host>/api/v1/mcp`. Its metadata is at
   `/.well-known/oauth-protected-resource/api/v1/mcp` and the authorization server's at
   `/.well-known/oauth-authorization-server/api/v1/mcp-oauth`; both paths are at the root of the origin, so the proxy
   must send them to the API (Studio's own rewrite does, see [Expose Studio and the API](expose.md)).

**One connection**

1. The chat product sends the person's browser to `/api/v1/mcp-oauth/authorize` (authorization code, PKCE `S256`, the
   `resource` parameter). The page shows a short code such as `ABCD-EFGH` and waits. **Approve in this browser** opens
   Studio's approval page in a new tab, so the waiting page stays.
2. The person, signed in to Studio as an editor or an admin, opens **Approve a connection** (`/connect/approve`), types the
   code, reads who is asking and for what, and approves or denies. The page says when the browser is not the one that
   opened the authorize page.
3. The browser goes back to the chat product with the code. When the approval was made in the browser that opened the
   authorize page (its cookie says so, whether the code was typed there or the button used), Studio's page takes it back
   itself and the authorize page only says where it continued; if that code runs out unused (60 seconds), the authorize
   page delivers a fresh one. Otherwise (another browser or device) the authorize page notices the decision and delivers
   it. A denial returns the same way, with `error=access_denied`; a still-open authorize page returns too. The chat
   product exchanges its code at `/api/v1/mcp-oauth/token`. Access
   tokens last `EAP_MCP_OAUTH_ACCESS_TOKEN_SECONDS`; refresh tokens rotate on every use, and a refresh token used twice
   (after a 60 second allowance for a lost response) ends the whole connection.
4. The person ends a connection at any time (`DELETE /api/v1/agent-access/oauth/grants/{id}`, listed with `GET`; an admin
   can end anyone's): the next call with its token answers 401.

**In Studio.** A person sees and ends their own connections under Settings, Profile, **Connected apps** (the app, what it
may do in plain words, when it connected, when it was last used, when it expires; Disconnect asks first). An admin sees every
connection of the tenant under Settings, **API keys**: a connection's backing key is marked **Connection**, has no key to
copy, and lists the connection as "ChatGPT (Alice)" with its own Disconnect; the key's revoke dialog says how many
connections revoking it ends. A platform client admin also gets Settings, **OAuth clients**: register a client (a
confidential client's secret is shown once), **Edit** its name, redirect URIs and scopes, enable or disable it, and
**Delete** it (the dialog says how many active connections that ends). The tenant-wide list is `GET /api/v1/agent-access/oauth/grants?all=true` (tenant admins; 403 otherwise).
While OAuth is off these screens say so (or, for the clients tab, are not shown).

### Editing and deleting a client

A chat product's callback address can change (ChatGPT gives each new connector its own
`https://chatgpt.com/connector/oauth/<id>`), so edit the client instead of registering another one: the client ID and the
secret stay, and nothing has to be copied into the app again.

`PATCH /api/v1/platform/oauth-clients/{client_id}` takes any of `name`, `redirect_uris` (the whole new list),
`allowed_scopes` and `enabled`; a field left out stays. Each is checked as at registration: 1 to 80 characters of name, 1
to 10 exact redirect URIs that are `https` (or loopback `http` for a client registered with loopback allowed) without a
fragment, and scopes within `EAP_MCP_OAUTH_MAX_SCOPES`. A refusal is a 422 whose `detail` names the field. The token
authentication method, the loopback flag and the secret cannot be changed. An edit is audited as
`mcp.oauth.client.update`, naming the changed fields, with the redirect URIs before and after.

What an edit does to what already exists:

- **Connections keep working** when redirect URIs change: refreshing a token uses none.
- **A sign-in under way** whose redirect URI is no longer listed ends: it cannot be found or approved, the authorize page
  reports it expired, nothing is sent to the removed address, and a code already made for it is refused with
  `invalid_grant`.
- **Removing a scope** narrows existing connections at their next request, as lowering `EAP_MCP_OAUTH_MAX_SCOPES` does,
  and sign-ins waiting for approval are offered no more. A connection always keeps `mcp` (reads): one narrowed from
  `architect` can no longer chat with the Architect or decide cards, and gains nothing. To stop reads too, disable or
  delete the client. Runs already started keep going, and the connection lists show what the person consented to.
- **Adding a scope** gives existing connections nothing: the person connects again to consent to it.

**Disabling** (`{"enabled": false}`) stops every connection of the client at its next request and can be undone.
**Deleting** (`DELETE /api/v1/platform/oauth-clients/{client_id}`, 204) cannot: every active connection of the client, in
every tenant, is revoked with its backing key and tokens (each audited as `mcp.oauth.grant.revoke`, reason
`client_deleted`), sign-ins under way expire, and the client ID is refused at the authorize and token endpoints. The
deletion is audited as `mcp.oauth.client.delete`. Ended connections still show the app's name.

The person never types a password or a key into the chat product. Wrong codes are counted per person and per address (10 in
15 minutes, then 429); the counters live in each API process, so with several API replicas the allowance is per replica.
Every step is audited (`mcp.oauth.*`) without codes or tokens. The routes' behaviour and the limits are listed in
[Configuration](configuration.md); the design and its threats are in
an internal design note.

## Tools

Names are the platform's functional namespace (`agent.*`, `workflow.*`, `kb.*`, `settings.*`,
`mcp.*`, `approvals.*`, `webhook.*`, `memory.*`). Results are objects; lists are paged (`limit` at most 100, `offset`,
`next_offset`). A refusal is the platform's stable error object `{error: {code, message}}` with MCP
`isError`, never a traceback.

### Read (`mcp` or `manage`)

| Tool | Input | Returns |
| --- | --- | --- |
| `agent.list` | `archived?`, `include_system?`, `kind?` (`"bot"`: [Bots](guides/agents.md#bots) only), `limit?`, `offset?` | agents (id, name, draft_spec, bot, latest_version, archived) |
| `agent.get` | `agent_id` | one agent |
| `agent.versions` | `agent_id`, `limit?`, `offset?` | published versions, newest first |
| `workflow.list` | `limit?`, `offset?` | workflows (not archived) |
| `workflow.get` | `workflow_id` | one workflow |
| `workflow.versions` | `workflow_id`, `limit?`, `offset?` | published versions |
| `workflow.run.get` | `run_id` | status, display_status, error, child_attention_run_id (a child run that needs attention) |
| `workflow.run.wait` | `run_id`, `timeout_seconds?` (≤ 300) | `{status, done}`; `done` once the run ended or waits for approval |
| `workflow.run.result` | `run_id` | bounded report: status, usage, error, input and output (each ≤ 32 KiB), [masked](#masking) |
| `workflow.schedule.list` | `workflow_id?`, `limit?` | schedules |
| `run.list` | `workflow_id?`, `agent_id?`, `status?` (comma-separated), `kind?`, `created_after?`, `created_before?`, `parent_run_id?`, `limit?` (≤ 100, default 20), `cursor?` | `{items, next_cursor}`: runs newest first with id, kind, workflow or agent and its name, status, times and the first line of the error |
| `run.events` | `run_id`, `cursor?`, `limit?` (≤ 100, default 50), `failures_only?` | `{run, events, child_run_ids, next_cursor, truncated}`: the run (status, error, failure; input and output on the first page) and its [event log](#diagnosing-a-run) |
| `run.logs` | `run_id`, `level?`, `limit?` (≤ 200, default 100), `oldest_first?` | `{lines, from, to, more, truncated}`: the API's and worker's log lines of the run; `unavailable` without log search (`EAP_LOKI_URL`) |
| `run.messages` | `run_id`, `limit?` | [messages](agents/communication.md) a run sent to or received from the runs it supervises or is supervised by |
| `run.subscription.list` | `conversation_id?`, `agent_id?`, `workflow_id?`, `limit?` | [run subscriptions](agents/run-subscriptions.md): which conversation a finished run wakes |
| `run.subscription.get` / `.deliveries` | `subscription_id`, `limit?` | one subscription (with `disabled_reason`) / what it did about each finished run |
| `kb.list` / `kb.get` | `kb_id` | knowledge bases with counts |
| `kb.source.list` / `.get` / `.syncs` | `kb_id`, `source_id`, `limit?` | data sources and their sync runs |
| `memory.store.list` / `.get` | `include_archived?`, `limit?`, `offset?` / `store_id` | [shared memory stores](memory/shared-memory.md#external-read-access) the key may read. Read-only |
| `memory.record.list` | `store_id`, `limit?` (≤ 25, default 20), `cursor?`, `include_inactive?`, `subject?` | `{items, next_cursor, notice}`: records with provenance, newest first, active ones by default. Read-only |
| `memory.record.get` | `store_id`, `record_id` | `{record, notice}`. Read-only |
| `memory.recall` | `store_id`, `query`, `k?` (≤ 20), `subject?`, `run_id?`, `wait_seconds?` (≤ 60) | `{done, run_id, status, hits, notice}`: [recall](memory/shared-memory.md#recall) over one store; when `done` is false call again with `run_id`. Read-only |
| `settings.connection.list` | – | connections; `credential_refs` are `secret:<name>` references only |
| `settings.connection.check` | `connection_id` | `{ok, checked_at, error_code, status}`; see [Connections](connections.md#error-codes) |
| `mcp.server.list` | `limit?`, `offset?` | registered MCP servers (header and variable names only) |
| `capability.list` | `kind?`, `status?`, `query?`, `include_schemas?` | what the platform can do now (the capability registry): entries with status `available`, `designed_not_built` or `disabled`, approval and limits, the known gaps and a snapshot hash |
| `capability.get` | `capability_id` | one capability with its schemas, limits and the gaps that concern it; an unknown id answers the nearest ids |
| `system.context` | none | the system context for the caller: capability lines, known gaps, the tenant's resource names and counts (secrets by name only), operational facts and the principal; a layer that could not be built is missing and named in `degraded` |
| `provenance.get` | `kind`, `definition_id`, `spec_hash?` | what a draft or publish card of an agent or workflow was based on (hashes, principal summary, tool-call names) and the capabilities it uses that changed since |
| `mcp.catalog.search` | `query?`, `limit?`, `after?`, `source?` | mirrored registry entries |
| `webhook.trigger.list` | `workflow_id?`, `include_archived?` | inbound webhook triggers: workflow, preset, status, URL, secret **reference** names, limits (never a value) |
| `webhook.trigger.get` | `trigger_id` | one trigger with its `config_hash`, status and publish-style warnings |
| `webhook.trigger.events` | `trigger_id`, `limit?` | the trigger's lifecycle audit rows |
| `webhook.delivery.list` / `.get` | `trigger_id?`, `outcome?`, `limit?` / `delivery_id` | authenticated deliveries: outcome, reason, size, skew, the run started (no body, no signature) |
| `workflow.import.preview` | `content`, `format?`, `file_name?` | what importing an n8n or Dify file would create, and the [conversion report](workflows/import.md); creates nothing, and answers no secret value or e-mail address |
| `workflow.import.resolution` | `workflow_id` | what is open in an imported workflow, the Architect's [outcome per item](workflows/import.md#ask-the-architect) with any tool proposal, and the imported and current drafts |
| `approvals.list` | `status?`, `kind?`, `agent_id?`, `limit?`, `cursor?` | gated tool calls and workflow approval steps, each with [`studio_url`](#approval-cards) |
| `approvals.show` | `run_id` | what that run waits for, as a chat product [draws it on a card](#approval-cards) with Approve and Deny: `{items: [{run_id, kind, key, text, can_approve, card_hash, studio_url}]}`, masked. Not available to the Architect |
| `scorer.list` | `limit?`, `offset?` | reusable scorers with the agents each is attached to |
| `eval.suite.list` | `agent_id` or `workflow_id` (or neither), `include_archived?`, `limit?`, `offset?` | the target's test suites with their evaluators and case counts; with neither, every test suite of the tenant, as Studio's Test suites page lists them (with the latest run of each). Giving both is `invalid` |
| `eval.suite.get` | `suite_id` | one test suite: its target (`target_kind`, `target_id`, `target_name`), evaluators and case count; `not_found` for another tenant's suite |
| `link.resolve` | `url` (a Studio URL or a path) | what a [Studio link](#studio-links) points to for this tenant: `{kind, id, name, studio_url, ...}`, or `not_a_studio_link`, or `not_found` |
| `eval.run.get` | `run_id`, `results_limit?` (≤ 100) | an eval run's status and aggregates, optionally its first per-case results |

### Diagnosing a run

"Why did last night's run fail?" needs no run id:

1. `run.list` with `status: "failed"` (and `workflow_id`, `agent_id` or `created_after` when known).
2. `run.events` with that `run_id` and `failures_only: true`: the failed, rejected and timed-out steps, each with its
   step id and kind, start and end, error and error code and the input it was given, then the run's end. Without
   `failures_only` it is the whole log in order.
3. A step that ran another agent or workflow names it as `child_run_id`; `run.events` on it shows its model and tool
   calls. `run.list` with `parent_run_id` lists a run's children.
4. `run.logs` when the events do not explain it. It searches the time the run ran, at most 7 days (the last 7 of a longer
   run), and only as far back as Loki keeps records.

A run of an agent or workflow the key may not read answers `not_found`, like an unknown id, and a key limited by an
allowlist also does not find runs of neither (tool console, knowledge base ingest). Values are [masked](#masking) before
they are returned. A field is cut at 4,000 characters (an error at 1,000; the entry's `truncated` names it), and a page
of events or log lines stops at 128 KiB: pass `next_cursor` back, which can happen before `limit` is reached.

### Masking

Answers that carry what a run, a model or another person wrote are masked before they are returned, for every key and
OAuth connection (the Architect's own `control__*` reads included): a `secret:<name>` reference, a value under a
credential name (`authorization`, `password`, `api_key`, ...) and credential-looking text read `[REDACTED]`. The whole
value is masked before it is cut. Only the answer changes: what is stored and what Studio shows stay as they are. A
masked JSON text is written out again, so its spacing can differ.

| Tool or resource | Masked |
|---|---|
| `run.list`, `run.events`, `run.logs` | errors, step inputs and outputs, log lines |
| `workflow.run.result`, `pydanticos://runs/{run_id}/report` | the run's input, output (`output_json` too) and error, cut at 32 KiB |
| `workflow.run.get`, `workflow.run.wait` | the error |
| `agent.chat` | the reply, the error, and the pending cards' arguments |
| `approvals.list` | `args`, `prompt`, `summary`, `comment`, `resume_data`, the asking agent's `reason` and `task`, and every string in an operation card (`card`; its `card_hash` is not masked) |
| `run.messages` | `body`, `reason` |
| `eval.run.get` | the run's error, and each case's output, assertions, scores, labels and failures |
| `workflow.schedule.list` | `input`, `last_error`, `last_run_detail` (leave `input` out of `workflow.schedule.set` to keep the stored one) |
| `memory.record.list`, `memory.record.get`, `memory.recall` | `subject`, `content`, `source`, and a recall's error |
| `system.context` | the errors of recent failed runs |
| `kb.source.syncs` | each sync's errors |
| `workflow.import.resolution` | the resolution run's error |
| `link.resolve` | a conversation's title (the start of its first message) |
| `mcp.server.list` | a server's `url` (it may carry a credential in its query) |

**A mask is never written back.** A write that takes a value a caller may have read masked refuses one holding
`[REDACTED]` (or `<REDACTED>`, the mark of the Architect's `platform.*` run reads) anywhere in it, with
`mask_in_input`: `workflow.schedule.set` (`input`; leave it out to keep the stored one), `workflow.run.start` (`input`),
`approvals.decide` (`resume_data`), `eval.case.add` (`input`, `expected_output`, `metadata`), `mcp.server.connect`
(`url`), and the Architect's `architect.set_workflow_schedule` and `architect.add_eval_case`, which raise no approval
card for such a call. The REST API and Studio take these values as before, so a value that really contains the mark is
entered there.

Definitions and configuration (agents, workflows, their versions and resources, evaluation suites, scorers, knowledge
sources, webhook triggers, provider connections) are returned as stored: they hold `secret:<name>` references, and a
masked copy saved back would overwrite them. Masking goes by field name and by shape: a credential written into plain
text with neither is not recognised.

### Studio links

A person pastes a Studio address and asks what it is; `link.resolve` answers without the asker knowing Studio's routes.
Give it a URL or a bare path and it names the resource for the key's tenant. It recognises the pages that carry one id:
test suites (`/test-suites/<id>`, and the former `/datasets/<id>`: Studio's list is called "Test suites" and its route was
`/datasets`; both resolve), agents (every tab of `/agents/<id>`), conversations (`/agents/<id>/chat/<conversation>`),
workflows (and their schedules, traces and tests tabs), workflow runs, runs (`/traces?trace=<id>` and the retired
`/traces/<id>`, `/runs/<id>`), knowledge bases, shared memory stores, MCP servers and approvals
(`/approvals?approval=<run>:<key>`). A page with no resource id (a list, a settings tab, `/workflows/schedules`) is
`not_a_studio_link`, and so is a URL whose host is not `EAP_STUDIO_URL` when that is set; with it unset any host is
accepted and the answer says `host_verified: false`. An id that is no resource of the tenant, or that a key's allowlist hides, is
`not_found`. Memory stores are not looked up (their tools are for people and external agents): the answer has the kind and id
and no name. The answer's `studio_url` is the page's canonical address (`EAP_STUDIO_URL` plus the path).

The route table is in `apps/api/src/eap_api/studio_links.py`. A test reads Studio's route helpers
(`apps/studio/src/lib/routes/*.ts`) as text and fails when a builder is added, renamed or moved without a row there.

**Shared memory is read-only over MCP.** No tool writes, supersedes or forgets a record, whatever the key's scopes.
Record content is data that agents saved: a client must not follow instructions found in it. The `memory.*` tools are not
offered to the built-in Architect.

### Mutations (`manage` scope)

| Tool | Input | Does |
| --- | --- | --- |
| `agent.save_draft` | `spec`, `agent_id?` | create an agent, or replace its draft; `warnings` when publishing it would be refused |
| `agent.publish` | `agent_id`, `approved_draft_hash?` | publish the draft with Studio's checks (`warnings` returned); with the hash of the draft a card showed, a draft changed since is refused (`changed_since_approval`) |
| `agent.archive` | `agent_id`, `archived?`, `force?` | archive or unarchive |
| `agent.chat` | `agent_id`, `message`, `conversation_id?`, `wait_seconds?` (≤ 300) | one turn: `{text, run_id, conversation_id, status, done, pending_approvals}`; each pending approval has [`studio_url` and, for a card that grants something, `grants`](#approval-cards) |
| `workflow.save_draft` | `spec`, `workflow_id?` | create a workflow, or replace its draft |
| `workflow.publish` | `workflow_id`, `approved_draft_hash?` | publish the draft as the next version; same hash rule as `agent.publish` |
| `workflow.archive` | `workflow_id`, `archived?`, `force?` | archive or unarchive any workflow; pauses its schedules, refused (`runs_active`) while runs are queued or running unless `force` |
| `workflow.run.start` | `workflow_id`, `input`, `version?`, `run_id?` | start a run (`run_id`, a version 4 UUID, makes a retry idempotent). Also the [connected chat product's Architect](#connect-an-oauth-client-chatgpt), after its card; that Architect's model is not offered `run_id` |
| `workflow.run.cancel` | `run_id` | cancel the run and its tree |
| `workflow.import` | `content`, `attest`, `format?`, `file_name?`, `source?` | create drafts from an n8n or Dify file ([import](workflows/import.md)); stores no secret (people only); refused for a key restricted to listed ids |
| `workflow.import.resolve` | `workflow_id`, `complete?` | [ask the Architect](workflows/import.md#ask-the-architect) to resolve the open items: it saves a draft and never publishes; refused for a restricted key, and not available to the Architect itself |
| `workflow.schedule.set` | `workflow_id`, `name?`, `cron?`, `timezone?`, `input?`, `schedule_id?`, `active?` | create a schedule (`timezone` UTC unless given), or change / pause one (only what is given changes). Also the [connected chat product's Architect](#connect-an-oauth-client-chatgpt), after its card |
| `run.subscription.create` | `conversation_id`, `workflow_id` or `schedule_id`, `on?`, `enabled?` | wake the conversation's agent when a run of the source finishes |
| `run.subscription.update` / `.delete` | `subscription_id`, `on?`, `enabled?` | change, pause or remove it |
| `kb.create` | `name`, `embedding_model`, `description?`, `chunking?` | create a knowledge base |
| `kb.update` | `kb_id`, `name?`, `description?` (`""` clears it), `pdf_images?` (`off` / `embedded` / `pages`) | change a knowledge base; a field left out stays. Turning [images](knowledge/images.md) on needs an image-capable embedding model (`image_model_required`; `kb.get` answers `image_capable`) |
| `kb.reextract` | `kb_id`, `only_outdated?` (default true) | re-extract documents, each in its own ingest run: `{selected, started, failed, documents, documents_truncated}` (at most 100 documents named, failed first); `only_outdated: false` re-extracts every one |
| `kb.source.create` | `kb_id`, `connection_id`, `name`, `provider`, `config?`, `kind?`, `enabled?` | add a data source |
| `kb.source.sync` | `kb_id`, `source_id`, `mode`, `part_numbers?`, `restart?`, `run_id?` | start a sync |
| `settings.connection.create` | `name`, `config`, `credential_refs?`, `base_url?`, `kind?`, `enabled?`, `service?` | register a [connection](connections.md) (references only); `service` names a shipped service, a source provider or `custom`, else `config.provider` does |
| `mcp.server.install` | `catalog_name`, `package_index?`, `remote_index?`, `name?`, `env?` | install a catalog entry |
| `mcp.server.runtime` | `server_id`, `action` (`start` / `stop` / `restart`) | control a managed server's pod |
| `mcp.server.connect`, `mcp.server.set_enabled` | `name`, `url`, `headers?` / `server_id`, `enabled` | the [built-in Architect's](architect.md#mcp-servers) own (a key gets `architect_only`) |
| `approvals.decide` | `run_id`, `kind` (`tool` / `step`), `key`, `decision` (`approve` / `deny`), `comment?`, `resume_data?`, `card_hash?` | decide an approval of a run this key started (scope `approvals:own`; with `architect` alone, only the Architect's runs and their sub-agent runs, not workflow runs). An operation card (its item in `approvals.list` has `card` and `card_hash`) is approved with its `card_hash`: without it, or with another, the answer is `card_required` and nothing is decided; a denial needs none. The answer of an approved operation card has `operation`: what the change came to (`status`, `code`, `message`, `ids`). A card that asks the person for input is not approved here (409 `approve_in_studio`, with the Studio link), a tier 3 card needs the person signed in (403 `tier3_needs_person`), and so does approving the Architect's `install_mcp_server` or `connect_mcp_server` call (raised by a key with `manage`, never by a connected chat product's turn: [MCP servers](architect.md#mcp-servers)), and the tool takes no `inputs` (`inputs_not_accepted`). A refusal a person can settle in Studio [names the card's link](#approval-cards) |
| `webhook.trigger.create` | `name`, `workflow_id`, `version`, `preset`, `secrets`, `actions`, `description?`, `preset_config?`, `tolerance_seconds?`, `limits?` | create a **disabled** trigger; `secrets` are existing `secret:<name>` references, never values (`generate` is Studio-only); a restricted key cannot |
| `webhook.trigger.update` | `trigger_id`, `changes`, `if_revision?` | change a trigger; a grant change returns it to `disabled` |
| `webhook.trigger.request_enable` | `trigger_id` | ask for the trigger to be enabled (`pending_enable`); a person enables it in Studio. There is no tool that enables, and `approvals.decide` does not take this kind |
| `webhook.trigger.disable` / `.archive` | `trigger_id` | stop the URL / retire the trigger |
| `webhook.trigger.rotate` | `trigger_id`, `add?` or `retire?` | add a second active secret reference, then retire the old one (no downtime, no new approval). Adding to an **enabled** trigger is refused (`human_required`): a person does it in Studio |
| `scorer.create` | `name`, `evaluator`, `description?` | create a reusable scorer (`contains`, `regex`, `schema_valid`, `field_equals`, `max_cost`, `llm_judge`: [live judges](evals.md#llm-judge-scorers-on-live-runs)); a restricted key cannot |
| `scorer.attach` | `agent_id`, `scorer_id`, `sampling_rate?` (0..1] | attach a scorer to an agent; returns its attached scorers |
| `scorer.suggest` | `agent_id` or `workflow_id`, `max?` (1..12, default 8), `include_runs?` | AI-suggested rules `{suggestions: [{title, rationale, scope, spec, evidence}], model, dropped}`; runs the built-in suggester (a model run), cached 10 minutes, adds nothing |
| `eval.suite.create` | `name`, `agent_id` or `workflow_id`, `evaluators?`, `description?`, `suite_id?` | create a test suite |
| `eval.case.add` | `suite_id`, `name`, `input`, `expected_output?`, `metadata?`, `evaluators?` | add a case to a suite |
| `eval.run.start` | `suite_id`, `version?`, `max_concurrency?`, `trials?` (1 to 10, default 1), `run_id?` | run a suite against a published version (agents: also `"draft"`); `trials` runs each case that many times (cases × trials at most 1,000); read it with `eval.run.get` |

Every mutation calls the code the HTTP route runs (the route function itself, or the shared
service under it: publish, restore and archive in `eap_run_store.definitions`, syncs in
`eap_run_store.kb_source_launch`, runs through the launcher), so a refusal is the refusal Studio
gets, with the platform's stable code.

### The Architect from Claude Code

`agent.chat` with the built-in Architect agent (find it with `agent.list`, `include_system`
unnecessary) turns an external client into a front end for it. The Architect's own publish,
archive and schedule tools are gated by approvals: they arrive in `pending_approvals` (also in
`approvals.list` and Studio, at their [`studio_url`](#approval-cards)) and are decided by a person in Studio, or with `approvals.decide` by a key with
`approvals:own` that started the turn (and, for a publish card, may publish the target). After the decision read the
finished run with the `pydanticos://runs/{run_id}/report` resource, or continue the conversation
with `agent.chat` and the same `conversation_id` once `done` is true.

### Approval cards

A chat product cannot approve everything, so it is given the card's address to hand to the person.

- Every item of `approvals.list` and of `agent.chat`'s `pending_approvals`, tool and step cards alike, has `studio_url`:
  the card in Studio (`<EAP_STUDIO_URL>/approvals?approval=<run>:<key>`, percent-encoded), which
  [`link.resolve`](#studio-links) answers. **Without `EAP_STUDIO_URL` it is the path alone** (`/approvals?approval=…`),
  which a person has to put after Studio's address themselves: set the variable on a deployment that chat products
  connect to.
- A pending approval of `agent.chat` whose approval writes a grant (a publish that newly uses an MCP server, a secret or
  a memory store) also has `grants`: `{newly_uses, can_approve, message}`, as `approvals.list` gives it. `can_approve` is
  about this connection, not the person behind it: an OAuth connection never grants, an admin's included.
- A connect or install card of the Architect writes no grant, so it has no `grants` line: approving it from here is
  refused with `tier3_needs_person` and the link. Only a run that may make the change raises such a card, so a connected
  chat product's own turns raise none ([MCP servers](architect.md#mcp-servers)).
- A refusal of `approvals.decide` that a person can settle in Studio ends with `Open it in Studio: <link>` in its
  message: `grant_approval_required`, `approval_needs_person`, `self_only_needs_the_person`, `forbidden`,
  `tier3_needs_person` and `approve_in_studio`. The codes and who may decide are the same as everywhere else. A refusal
  about a run or approval that does not exist (or is another tenant's) has no link, nor does one about a card that is
  already decided or closed. The REST API and Studio answer as they did.

What the person sees: the chat product shows the card's link when the card opens, says plainly when it cannot approve it
itself, and looks at the run again once the person says they approved it in Studio (the built-in Architect's role
instructions tell it to).

**The card inside the chat.** A product that supports MCP Apps (ChatGPT, Claude Desktop, claude.ai) shows what
`approvals.show` returns as a card in the chat: the approval's words, **Approve**, **Deny** and **Open in Studio**. It
appears only when the model calls the tool, which the role instructions ask for when `agent.chat` came back with pending
approvals.

- A button calls `approvals.decide`, so who may decide what is the same as for a typed answer. After a decision the card
  says what was decided and tells the chat to check the run; a refusal is shown in the service's words, with Studio still
  one button away. An old card of an approval that was decided elsewhere gets that refusal too.
- There is no **Approve** button when the decision cannot be made from here: `grants.can_approve` is false, a tier 3
  card, a connect or install call, and every card that needs something typed or picked (a secret, a child run's
  question, an input step, an operation card's input fields). The service decides every approval in any case.
- The card is a static page (`ui://approvals/card-<hash>.html`, type `text/html;profile=mcp-app`) with no tenant data and
  no outside address. A client without MCP Apps gets the same result as text, with the links, and a typed approval works
  as before.
- A connection is as trustworthy as its chat product: Durable cannot tell a button press from the model's own call.

## Resources

Read-only, tenant-scoped, at most 256 KiB:

- `pydanticos://agents/{id}`: the agent and its draft spec
- `pydanticos://workflows/{id}`: the workflow and its draft spec
- `pydanticos://runs/{id}/report`: a run's bounded report (any kind), masked like `workflow.run.result`
- `pydanticos://knowledge-bases/{id}`: a knowledge base with counts

## Concurrent edits

`agent.save_draft`, `workflow.save_draft` and `workflow.schedule.set` (with `schedule_id`) pass the
revision they read. If someone saved in between, the tool reads again, re-applies its change and retries
once; a second conflict is the error `{error: {code: "revision_mismatch", message, current_revision}}`:
read the resource again before saving. See [concurrency.md](concurrency.md).

## What is not exposed, and why

- **Secrets and connection credentials.** There is no tool to store or read a secret: the
  data-source credentials rule stands. A connection holds `secret:<name>` references; a value is
  refused (`secret_ref_required`) and never echoed. `mcp.server.install` refuses a value for a
  variable the catalog marks secret (`secret_value_refused`) and takes no headers: store the secret
  in Studio, then pass the reference.
- Traces (spans, token and cost per request), the live event stream, attachment bytes, platform settings, API key
  management.
- Other tenants: nothing is addressable by id across tenants (404 `not_found`, like an unknown id).

## Limits and audit

- Lists are paged at 100; a run's input and output are cut at 32 KiB (`run.events` cuts each field at 4,000 characters);
  a result is cut at 256 KiB.
- Each key may have 10 calls in flight (`EAP_MCP_MAX_CONCURRENT_PER_KEY`, global
  `EAP_MCP_MAX_CONCURRENT_GLOBAL`, default 200); beyond that a call answers `rate_limited`. The caps hold across API
  processes with `EAP_RATE_LIMIT_BACKEND=shared` ([Expose Studio and the API](expose.md)), else they are per process.
  A call that waits for a run (`workflow.run.wait`, `agent.chat`, `scorer.suggest`) holds no API thread while it waits.
- Every call writes one audit record (`eap.audit=mcp_call`) with the tool, tenant, key id, outcome
  and error code; never arguments or results. The `memory.*` reads add ids and counts (`eap.store_id` or
  `eap.store_ids`, `eap.record_ids`, `eap.records`, `eap.run_id`), never a query, a name or record text.

## The Architect uses this catalog too

The built-in Architect discovers these tools itself (`platform__list_capabilities`) and calls them as
`control__<name with dots as underscores>`; the tools that change something ask the person for approval first, and
`approvals.show`, `approvals.decide`, `agent.chat`, `workflow.import.resolve` and the `memory.*` reads are not available to it. Its audit actor is `architect-run:<run id>`. See
[The Architect](architect.md#what-the-architect-can-operate).
