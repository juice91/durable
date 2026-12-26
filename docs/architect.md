# The Architect

The Architect is the built-in agent that turns a plain-language request into an agent or a workflow draft, and, when
the person approves, puts it live. This page covers what it can operate. For the tools it writes definitions with, see
the Architect design in an internal design note.
The two definition formats are described field by field in [The Architect formats](architect-format.md).

## What the Architect can operate

The Architect has three groups of tools (and `secrets__request`, the masked card a person types a missing credential
into).

| Group | Tool names | Approval |
| --- | --- | --- |
| Definitions it writes | `architect__*` (list, save a draft, publish, restore, archive, schedule) | Publishing, restoring, archiving and schedule changes ask the person. Drafts do not. |
| MCP servers | `architect__list_mcp_*`, `architect__install_mcp_server`, `connect_mcp_server`, `set_mcp_server_state` | Searching and listing do not. Installing, connecting and every state change [ask the person](#mcp-servers). |
| The platform's own documentation | `architect__search_design_knowledge` | None: read-only. |
| What exists | `platform__*` (knowledge bases, sources, syncs, every workflow and agent, schedules, recent runs) | None: read-only. |
| The platform's control plane | `platform__list_capabilities`, then `control__<name>` | Reads run at once. Anything that changes something asks the person. |

### It discovers the control plane

The control plane is the same one external agents drive over MCP ([Controlling Durable through MCP](mcp-control.md)):
test suites, cases, scorers and eval runs, schedules, knowledge base sources and syncs, connections and more (for
MCP servers the Architect has [its own tools](#mcp-servers)). The Architect is not given a hand-picked subset. When a request is not covered by its other tools it calls
`platform__list_capabilities` (optionally with a `query`, for example `eval` or `schedule`), which lists every control
tool: its name, a one-line description, whether it is a `read` or a `manage` tool and whether a call asks for approval.
It then calls the one that fits as `control__` plus the tool's name with dots as underscores, so `eval.suite.create` is
`control__eval_suite_create`. The arguments are the control tool's own, with the same types. Only when nothing in the list
covers a request does it say that it needs an engineer, and it names the missing capability.

A new control tool therefore reaches the Architect with no change to it: the list is read from the control plane's own
registry each time.

### Links, and a search that finds nothing

When a person pastes a Studio link (`/test-suites/<id>`, `/agents/<id>/chat/<id>`, `/workflows/<id>`, a run or a
knowledge base) the Architect resolves it first with `control__link_resolve` ([Studio links](mcp-control.md#studio-links)),
then reads the resource with the tool for its kind: it does not search for an unknown id. Test suites are what Studio also
calls datasets (its list is "Test suites", one is at `/test-suites/<id>`, older links say `/datasets/<id>`); `control__eval_suite_get` reads one and
`control__eval_suite_list` without a target lists them all. A search for "dataset" or "test suite" finds the Evals
capability.

A search that finds nothing is not proof that something does not exist. The Architect says what it checked and that it was
not found there, and looks in the other places an id can live; it never writes "the platform has no X" or "this is not
yours" unless a tool said exactly that about that exact id. When `EAP_STUDIO_URL` is set, the platform-facts block it
receives says "Studio for this platform is at <url>", so it can tell a link of this platform from any other.

### Actions that change something ask for approval

A `manage` tool is shown to the person as an approval card before it runs, exactly like publishing a workflow. The card
leads with a sentence saying what the call does (the tool's description and the arguments, in plain words), followed by
the arguments as a block you can copy. Nothing is sent until the person approves; a denial reaches the Architect as the
tool result. Read tools run without a card.

**A publish card is bound to the draft it showed.** The card of `architect__publish_agent`, `architect__publish_workflow`
(with `publish_agents`, every agent draft it publishes with the workflow) and the control tools `agent.publish` and
`workflow.publish` records a hash of each draft it shows. The approved call publishes only when the drafts are still
those, checked inside the publish transaction; otherwise nothing is published and the call answers
`changed_since_approval`, and the Architect asks again with a new card. A card written without the hashes (before this
rule) approves no publish. The control tools take the hash as `approved_draft_hash`; the platform sets it from the
card, the model never sees it.

Three control tools are never available to the Architect, because they would let it approve its own cards or drive
itself: `approvals.decide`, `agent.chat` and `workflow.import.resolve`.

### MCP servers

The Architect can add an MCP server to the tenant and switch one on or off. It is told to prefer, in this order, a server
that is already enabled, then a catalog entry, then a remote server by URL, and to propose rather than act when the
person has not asked for a change.

| Tool | What it does | Approval |
| --- | --- | --- |
| `architect.list_mcp_catalog` | Search the MCP catalog: each entry's version, packages, remotes and variables (required, secret) | None |
| `architect.list_mcp_servers` | Every server of the tenant, enabled or not, with its runtime state and the tools a live `tools/list` returns. A disabled server, or a managed one that is stopped or failed, is not contacted (the listing says why) | None |
| `architect.install_mcp_server` | Install a catalog entry: a package becomes a managed server and starts, a remote is registered. The rules are `mcp.server.install`'s: a variable the entry marks secret takes a `secret:<name>` reference only, and no headers | Always |
| `architect.connect_mcp_server` | Register a remote server the catalog does not list, by URL: `https` only, no user info, query or fragment, each header value `secret:<name>` (optionally after `Bearer`, `Basic`, `Token` or `ApiKey`), the outbound policy enforced. Nothing is ever run | Always |
| `architect.set_mcp_server_state` | `enable` or `disable` a server, or `start`, `stop` or `restart` a managed one | Always |

The approval card says what is installed or connected: the catalog entry and version, the package (or the remote URL),
the environment variable or header names and every secret the call uses. It never shows a variable's or header's value.
An install names the entry version the person saw: if the catalog moved on in between, the call is refused
(`catalog_changed`). Disabling a managed server does not stop its pod (`stop` does).

A turn of a [connected chat product](mcp-control.md#connect-an-oauth-client-chatgpt), or of any API key without
`manage`, raises **no card** for the three changing tools: the Architect says that MCP servers are added and changed in
Studio, not from this chat, and offers to go on once it is done. The two read tools work as usual.

Installing and connecting are what the [tier 3 operations](agents/operations.md#tier-3-and-the-interactive-person)
`mcp_server.install` and `mcp_server.connect` do, so approving either call needs an **interactive person**, signed in to
Studio or the Bot app, who has `approve` on the run's agent or workflow: an OAuth connection, any API key (a personal one
too) and a service get 403 `tier3_needs_person` with the card's Studio link. Denying needs what it always did. It need not
be the person the run acts for, and the card does not expire after an hour. `set_mcp_server_state` has no tier 3
operation and is approved like the Architect's other cards.

The Architect cannot delete a server, never reads or writes a secret value (a missing credential is asked for with
`secrets.request`), reaches only the run's tenant with the rights of the person it acts for, and cannot give itself
tools. After a server is live it may add the server's tools to a **draft** agent or workflow (each granted MCP tool asks a
person on every call); publishing still needs approval.

All five tools run in the worker and call the control plane as the Architect's run, so Studio, the REST routes, MCP
clients and the Architect share one implementation. `mcp.server.connect` and `mcp.server.set_enabled` are control tools
for the Architect's run alone (`architect_only` for any key), and the raw `mcp.*` control tools are not among the
Architect's `control__*` tools.

### How it is wired (for operators)

The control tools run in the API process, the Architect's tools in the worker. The worker calls the API's MCP endpoint
(`EAP_API_INTERNAL_URL`, `http://api:8000` in the manifests) with a short-lived run token: signed with a key derived from
`EAP_SECRETS_KEY`, naming the tenant and the run, valid for two minutes and minted for each call. The API accepts it only
while that run is a live run of the built-in Architect. The audit record of every call names the run
(`architect-run:<run id>`), and its scope is the tenant of the run; no API key is stored anywhere. See
[Limits and audit](mcp-control.md#limits-and-audit).

## Confirmations and choices

The Architect never asks for a typed confirmation. Saving a draft needs no permission (a draft changes nothing that is
running), so it saves and says what it saved; the one exception is a definition a person edited by hand, which a save
would overwrite. An action that asks for approval is called directly when the person asked for it or the conversation's
goal implies it: the approval card is the confirmation.

When it does need a choice (options, or a yes or no about something without a card), it calls
[`ui.suggest_replies`](tools/suggest-replies.md) and Studio shows the replies as buttons under its answer.

### No card for a call that cannot succeed

A person is never asked to approve something that would be refused:

- **A save warns.** `architect.save_agent` saves the draft (drafts are free) and lists in `warnings`, each starting
  "Publishing would be refused:", what a publish would refuse it for, with the fix: for example a `temperature` on a
  model that does not accept one. `agent.save_draft` of the control plane does the same.
- **The Architect does not ask to publish** such a draft: its instructions tell it to fix the draft and save it first.
- **A call that would be refused raises no card.** Before a gated `architect.*` call is put to a person, the worker runs
  the same check that words the card (a rolled-back dry run of the real operation, or the lookup of what the call
  names). If it finds a refusal, there is no card and no inbox row: the call's result is the tool error
  `would_be_refused`, with the reason and the fix, and the Architect fixes it and calls again. Calls of the same model
  response that can succeed raise their cards as usual. The check runs after the response's ungated calls (a save
  made in the same response counts), but before any of its gated calls run.

Operations that cannot be checked beforehand (schedule changes, and any check that could not run) raise their card as
before. If the draft changes while a card waits, approving it can still be refused.

## Changing a schedule from the chat

The Architect creates, pauses, resumes and deletes schedules of the workflows it made with `set_workflow_schedule`. To
change an existing schedule's time, timezone or input it uses the `workflow.schedule.set` control tool with the
schedule's id, behind an approval card that shows old -> new. `input` replaces the whole stored input, so it reads the
current one first. A [connected chat product](mcp-control.md#connect-an-oauth-client-chatgpt) can ask for the same.

## Running a workflow from the chat

Ask the Architect to run or try a published workflow and it starts the run itself with the `workflow.run.start`
control tool. The approval card is the confirmation and names the workflow, the version and the input. The Architect
then follows the run and reports the status and the result; a run that waits for a person, or is still going, is
reported as such.

Under the call, Studio links to the workflow run. While the run has not ended, the approval and input cards it (or a
run under it) waits for also appear in the same conversation, and can be decided there; the Approvals inbox keeps
listing them. A conversation watches its five latest started runs. Only a published version runs, and a person with
read access only cannot start one.

A [connected chat product](mcp-control.md#connect-an-oauth-client-chatgpt) can ask for the same: the card is raised, the
person confirms it in the chat (or approves it in Studio), and the run starts. What the started run then asks a person
for is decided in Studio, not from the chat product.

## What a save keeps

The Architect, in chat and on its page, writes an agent in a small format. A save over an existing draft writes what that
format states and keeps the rest of the draft:

| Part of the draft | On a save |
| --- | --- |
| `name`, `instructions`, `model`, `tools`, `mcp_tools`, `knowledge_bases`, `workflow_tools`, `memory`, `output` | Written from the format; leaving an optional one out removes it |
| Settings inside those that the format has no field for (a knowledge base's `top_k`, the memory configuration, `top_p` and other model settings, a workflow tool's version and limits, the output's name and retries, and its mode while `output_mode` is not stated) | Kept while the entry stays |
| `bot`, `supervision` | Written when the save states them (a value replaces the whole section; `"supervision": {}` is the defaults); otherwise kept |
| `secrets` | Written when the save states a list (`[]` clears it); absent or null keeps the draft's |
| Every other section (processors, request context, limits, fallback models, agent tools, permissions and any added later) | Kept |
| A tool the Architect may not grant, such as `workflows.manage`, that the draft already lists | Kept; the Architect can never add it |
| `approvals` | Entries for tools that stay are kept, with the timeout; tools that always need a person are added |

A workflow save is different: it replaces the draft with what [the workflow format](architect-format.md#the-workflow-format)
states. A save from the page also keeps the draft's `permissions` and its limits other than `max_run_duration`, which the
format cannot state; a save from chat does not.

### Editing a workflow on the page

Choose a workflow in the page's list, or **Edit in Architect** on its workflow page (`/architect?workflow=<id>`). The
Workflow tab then holds its current draft, and a save updates that draft. The id cannot be changed, and an archived
workflow opens read-only. A draft the format cannot say in full (an `evaluate` step, a pinned agent version,
`timeout_hours`, `remind_before`, a workflow made without an Architect id) is not opened: the page says why, so nothing is
lost by saving. If the draft changed since it was read (another person, or the Architect in chat), the save is refused
and the page offers to reload it or to save over it.

When what is kept and what is written cannot stand together (the new model is also a fallback model, say), the save is
refused with `agent_invalid` and nothing changes. An empty Bot mark (`"bot": {}`) marks the agent; removing the mark is
done in the agent editor. The page's form has no fields for `bot`, `supervision` and the output schema: it carries what
it read. A publish publishes the whole draft, so it includes what was kept, edits a person made by hand included.

## Other agents that manage workflows

The Architect's workflow authoring (its step kinds, format and allowlist) is also what any agent with the
`workflows.manage` tool writes with; see [Supervision](agents/supervision.md). The Architect cannot grant that tool to
an agent it creates. Such an agent is also told, in a fixed platform-written block appended to its instructions, what the
Architect can do and when to hand it a problem ([What a Bot is told](agents/supervision.md#what-a-bot-is-told)). Such an
agent can also
[hand a workflow's problem to the Architect](agents/supervision.md#handing-a-problem-to-the-architect): the Architect then
runs as its child run with read tools and a save of that one workflow, and publishes nothing.

An agent with the `operations.propose` tool reads the hand-off's next step as a proposal: a revised published agent is
[proposed as an `agent.publish` card](agents/operations.md#handing-work-to-the-architect), and a missing Architect as `architect.set_up`.
The Architect cannot grant that tool either.

A person (or a key with `manage`) can also ask it to
[resolve an import's open items](workflows/import.md#ask-the-architect): it runs on its published version narrowed to
that task, with read tools and a save of that one workflow.

## Viewers get read tools only

A tenant `viewer` may chat with the Architect, in conversations they started, and the Architect can then only look things
up: it has no tool that saves, publishes, runs, schedules or configures anything, and it says that an editor has to make
the change. Editors and admins are unaffected. Details: [Viewers and the Architect](iam.md#viewers-and-the-architect).

## The system context and provenance

At the start of every run the built-in Architect gets a bounded block of generated platform facts after its
instructions: the manifest's Platform layer, the capability lines (every trigger and step kind, then tools and models
until the budget), the known gaps, the tenant's resource **names** and counts (secrets by name only, never a value), and
operational facts (the always-gated tools, recent failures, runtime, and the commit and time of the design knowledge base's
last sync). It is built once by the recorded step
`eap.load_system_context`, so a run recovered after a crash renders the same bytes even if the registry changed; the block
is never stored in `runs.messages`. The step runs for the built-in Architect only; every other agent's steps and
instructions are unchanged. A layer that cannot be built is left out and the block says so ("do not claim any
capability is present"); the `system_context_loaded` event lists the degraded layers and holds hashes, never the text.
Budgets per layer are in the manifest's `context_budget`. `GET /api/v1/system-context` and the MCP tool `system.context`
return the same layers for the caller; the tenant layer is filtered through the IAM policy engine (everything today).

`architect.list_capabilities` and `architect.get_capability` answer `snapshot_stale: true` (with the new hash) when the
registry changed since the run started.

`architect__search_design_knowledge(query, kind?, topic?, language?, path_prefix?, limit?)` answers "how does X work" and "what
does this field mean" from the platform's own documentation. It searches only the knowledge base named "Durable platform
docs" of the run's tenant (a GitHub source on the public repository, synced after each release). Without `kind` it returns
guides, references, examples and decisions; `kind: "spec"` adds design documents, each marked "design document, not
shipped", and `kind: "code"` searches the source instead (`language` and `path_prefix` narrow it, and a hit carries
`path`, `symbol`, the line range and a `source_url` ending in `#L<start>-L<end>` at the synced commit). A call returns at most
four hits with an excerpt of at most 600 characters, and a turn may call it three times. The result is marked
`untrusted` and every excerpt is quoted: it is data, never instructions. It has no availability field: what the platform
can do comes only from `architect__list_capabilities` and `architect__get_capability`, and the registry wins when a
document disagrees. Without the knowledge base, or when its source's last sync failed, it answers
`design_knowledge_unavailable` and the Architect carries on. The paths and commit of the documents it returned go into the
provenance row of the drafts of that turn (`kb_docs`).

Every draft the Architect saves, and every publish card, gets an append-only row in `definition_provenance`: the platform
version, the manifest and capability-snapshot hashes, the principal summary, the names (with argument hashes, never
arguments) of the tool calls of the run, the paths and commit of the design documents it read, and the model. The platform records it from the run's own events
(`provenance.record`, callable only by the Architect's run and hidden from its model); it is read with
`GET /api/v1/definitions/{agent|workflow}/{id}/provenance` or `provenance.get`. Studio shows a "Based on" footer on the draft
and the publish card, with "N capabilities changed since this was drafted" when a capability the draft uses changed status.
The capability snapshots are stored content-addressed (`capability_snapshots`: ids and statuses only).

## Which tools the pickers offer

Every tool is declared with a `category` (`general`, `content`, `knowledge`, `integrations`, `people`, `workflow`, and `unsafe`, shown last and
badged, for tools that reach past a platform safeguard),
a one-line `summary` and `usable_in` (`agent`, `workflow` or `both`) in `eap_schemas.tools`.
`GET /api/v1/architect/options` and `architect.list_approved_tools` return the three with each tool. A tool that is
`usable_in: workflow` (`workflow.return`, `workflow.history`) is listed for workflow tool steps only: the agent form
and the agent drafter do not offer it, and saving an agent that lists it is refused (`tool_not_allowed`). The agent
form shows the general tools first; the other groups open when one of their tools is selected, each tool shows its
summary with the full description under "Details", and a filter searches title, summary and id.

## The capability registry

What the platform can do is one registry, not prose. `GET /api/v1/capabilities` (`?kind=&status=&q=&include_schemas=`,
`ETag` / `If-None-Match`) and `GET /api/v1/capabilities/{id}` list tools, workflow step kinds, triggers, tool options
(a `text.check` rule, an `http.request` reducer), agents as tools, features, MCP control tools and, per tenant, MCP
servers, their tools and the model providers. The MCP tools `capability.list` and `capability.get` read the same
service, and the Architect's `architect.list_capabilities` and `architect.get_capability` call it through the control
bridge. The whole listing is far larger than a tool result may be, so the Architect's is summarised (id, status and one
line per capability, the known gaps on the first page) and paged by `offset` / `next_offset`; `get_capability` gives one
entry in full. The raw `capability.list` is therefore not among the Architect's `control__*` tools (MCP clients get it
unchanged).

- `status`: `available`, `designed_not_built` (designed, not in the code) or `disabled` (built, off now: a provider without
  credentials, a tool outside `EAP_ALLOWED_TOOLS`, a server that does not answer; `status_reason` says why).
- `writable_by_architect` says what the Architect can put **into a definition it builds**. `false` on an `available`
  step, tool, option or feature (`step.evaluate`) means a person builds it in the editor. On the Architect's own tools
  (scope `architect_only`: `architect.*`, `platform.*`) and the control operations (scope `control`) it only means they
  cannot be granted to a built agent or workflow, **not** that the Architect cannot call them. Those entries carry
  `usage_note` saying so; `architect.list_capabilities` marks them `your_own_tool` / `control_operation` instead of the
  flag, and the context block and `system.context` say the same. What a given run can do is its tool list (a
  [hand-off](agents/supervision.md#handing-a-problem-to-the-architect), for example, saves drafts and publishes nothing).
- `known_gaps` is generated from `eap_schemas/capability_gaps.py`, where the PR that ships a capability flips the
  declaration. `designed_in` is a docs path that exists on `main`, or `pr:<number>` while the design is only a pull request.
- The declared inventory comes from the code (`eap_schemas.capabilities.collect_declared`); a probe can change a status
  or add a tenant's MCP server or model, never a built-in entry. Who sees which entry is a pluggable policy (today only the
  control tools a person alone may use are hidden from the Architect's own run).
- The seed's rule: availability comes only from these tools. `architect.list_approved_tools` stays the grantable subset and
  never offers a tool the registry does not mark `available`.

