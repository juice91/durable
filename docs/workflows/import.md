# Import from n8n and Dify

Import turns an n8n workflow (JSON) or a Dify app (YAML) into **drafts**: workflows and agents in the
[Architect formats](../architect-format.md), with a report of what converted, what is left open and what you must set up.
Nothing is published, scheduled or triggered, and no connection or knowledge base is created. A secret is stored only
when a person ticks it in the preview ([Secrets](#secrets)).

Import only a file you may use: one you wrote, or whose licence or author allows it. You attest this when you create the
drafts.

## Import a file

In Studio, open **Workflows → Import**, choose the file, read the report, confirm its [secrets](#secrets) and
[e-mail inputs](#e-mail-addresses) and select **Create drafts**. Through the API:

```sh
jq -Rs '{content: .}' flow.json | curl -X POST "$API/api/v1/workflow-imports/preview" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d @-

jq -Rs '{content: ., attest: true, source: "https://example.com/where-it-came-from"}' flow.json |
  curl -X POST "$API/api/v1/workflow-imports" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d @-
```

| Call | Does |
|---|---|
| `POST /api/v1/workflow-imports/preview` | `{content, format?, file_name?}`: the drafts, the report and what to confirm (`secrets`, `emails`, `can_store_secrets`, `session_id`, `session_expires_at`); creates nothing |
| `POST /api/v1/workflow-imports` | the same plus `attest: true`, `source?`, `session_id?`, `secrets?: [{key, name, reuse?, value?}]`, `email_defaults?: [key]`: creates the drafts, 201 |
| `GET /api/v1/workflow-imports` | past imports |
| `GET /api/v1/workflow-imports/{id}` | one import with its report |

Agents over [MCP](../mcp-control.md) use `workflow.import.preview` (any key with the `mcp` scope) and `workflow.import`
(a key with `manage` that is not restricted to listed agents or workflows). The Architect imports only after you approve
the card. Neither stores a secret, and neither is answered a secret value or an e-mail address of the file.

## Secrets

A literal credential in a header, a query parameter, a credential field of a JSON body or a Dify API key becomes a
`secret:import-...` reference. The preview lists each one with its node and field and a suggested name. For each, you
decide:

- **Save as secret** (unticked by default): the value is stored as a tenant secret under the name you give, and the
  draft refers to `secret:<name>`. Leave the masked input empty to store the file's value, or type another.
- A name that exists is refused (`secret_name_taken`) unless you choose **Reuse the stored value**: the draft refers to
  it and its value is not changed.
- Everything else stays a placeholder, listed in the report under the secrets to store.

Storing needs a signed-in person who may create secrets (reusing one: who may grant its use). API keys, MCP clients and
runs cannot (`not_a_person`): this is how every credential enters the platform. The drafts, the secrets and the record
are written in one transaction.

The file's values never reach the browser from the server. The preview keeps them in a session: encrypted with the
platform key (`EAP_SECRETS_KEY`; without it nothing is kept and you store the secrets in Settings), bound to you and to
that file, and deleted when you create the drafts or after 15 minutes (the API clears expired ones at its next
maintenance round, at most five minutes later). A session that expired answers `import_session_expired`: choose the file
again. Reading the same file again replaces your earlier session. A name may not contain a secret value
(`secret_name_holds_value`), and one name cannot take two different values (`duplicate_secret_name`).

Each secret an import stores gets the [tags](../secrets.md#tags) `source:import`, `source:n8n` or `source:dify`, and
`import:<import id>`, so `GET /api/v1/secrets?tag=import:<id>` lists what one import stored. A reused secret keeps its
tags.

A secret written elsewhere (in instructions, a script, a free-text body or the user part of an address) is removed and
not offered.

## E-mail addresses

Each address found in a node's parameters becomes an input of that workflow, named after the field (`notifyTo` becomes
`notify_to`). Where a step used the address it now reads the input, and the input is required. One address is one input
per workflow. The report lists the inputs, never the addresses.

In the preview you can tick **Use the file's address as the default** per input (unticked by default). The address is
then kept in that input's schema (`default` with `"x-eap-apply-default": true`), and a run whose input leaves it out
reads it. Nowhere else keeps it: not the import record, the audit log, logs or errors.

An address in text a draft cannot read an input from (agent instructions, a prompt to a person, a condition that
compares part of a text) is removed or left as an open item; its input is still listed. A chat app that becomes only an
agent has no workflow, so its addresses are removed.

## Rules

- Creating needs the right to create both workflows and agents.
- Everything is written in one transaction: the agent drafts, the workflow drafts, the import record and an audit row
  (`workflow.import`: format, content hash, counts). A failure leaves nothing.
- Import never changes a definition you have. A name that is taken gets a number, such as `Report (2)`.
- The file is not stored (the secret values of a preview are, sealed, for minutes: [Secrets](#secrets)). The record keeps its hash, its name, the source address you gave, who attested, the ids of the
  drafts and the report. The report holds codes, ids and node types, no text of the file. Apart from the record, each
  created workflow's draft as written and its open nodes' cleaned parameters are kept for
  [the Architect](#ask-the-architect).
- A file is at most 2 MiB, 500 nodes and 2000 connections. YAML aliases are refused. A refusal answers a code
  (`too_large`, `parse_failed`, `unknown_format`, ...) without any of the file's text; `import_busy` (429) means other
  files are being converted.

## What is converted

Triggers become suggestions in the report. Model nodes become agents (on your default model; the report names the one the
file used), plain HTTP requests become `http.request` steps, branches, loops, waits and human input become the matching
steps. Credential blocks, pinned and execution data, webhook addresses and notes are dropped; a literal key becomes a
[secret](#secrets) and an e-mail address a [workflow input](#e-mail-addresses).

**MCP tools.** An n8n MCP client node in the main flow, and a Dify tool node of an MCP provider, become an
[`mcp_tool` step](authoring.md#mcp-tool-steps) when the file names the tool. The step has no server: the report lists
the connection to make (`mcp_server`) and an open item `mcp_server_unbound`, and publishing refuses until you choose
one of your servers. An MCP tool that an agent node offers to its model stays a connection of the agent; a node whose
tool name is an expression, or no plain name of at most 64 characters, stays an open item (`mcp_tool_as_a_step`). App
nodes (mail, spreadsheets and so on) are not mapped to MCP tools.

Nothing is evaluated: only plain references to an earlier step's output are kept. Code, scripts, most expressions and
service nodes become **open items**: a step that does nothing, shown on the draft, which publishing refuses until you
replace it. (An `mcp_tool` step without a server is an open item too, finished by choosing the server.) Many real files come out partly converted.

**Continue on error.** The source's setting becomes `on_error: continue`, which keeps an error but not a lost answer: a
write (an `http.request` with any method but `GET`, or an `mcp_tool` step) that was sent and got no complete answer ends
the run `needs_attention`, where n8n or Dify would have gone on. The report warns `lost_write_stops_run` on each such
step, so the outcome is at most `partial`. An `mcp_tool` step is warned because the file does not say whether the tool
only reads; a tool pinned as read-only at publish does not stop the run this way.

| Report outcome | Means |
|---|---|
| Converted (`lossless`) | everything has an equivalent |
| Converted, needs setup (`needs_setup`) | store the secrets, make the connections or give the inputs it names |
| Partly converted (`partial`) | open items or warnings to check |
| Nothing converts (`rejected`) | no node has an equivalent; the drafts would be all open items |

## Ask the Architect

The [Architect](../architect.md) can work through what an import left open. In Studio, **Ask the Architect to resolve
open items** is in the import preview (it creates the drafts first, after your attestation) and on an imported
workflow's page while it has open items: a todo step, a secret the report names that is not stored, or a connection a
step still lacks.

| Call | Does |
|---|---|
| `POST /api/v1/workflows/{id}/import-resolution` | `{complete?}`: start it, 202; one at a time per workflow |
| `GET /api/v1/workflows/{id}/import-resolution` | `{open_items, original, draft, resolution}`: the latest outcomes, with the draft as imported and as it is now |

Over [MCP](../mcp-control.md): `workflow.import.resolve` (`manage`) and `workflow.import.resolution`.

**Who may ask.** A signed-in person, or an API key with `manage` that is not restricted to listed ids, with `edit` on
the workflow and `run` on the Architect. A run never may. The Architect then acts with that person's or key's rights.

**Model.** Text of an imported file is only sent to a model of the platform's own gateway (a `litellm:` model). With
any other model set for the Architect the request is refused (`architect_model_not_gateway`) and nothing runs.

**What the run gets.** The tenant's built-in Architect, on its published version narrowed to this task: its read tools,
`save_workflow` for this workflow only, and a structured answer. It has no memory, no control plane and no tool that
publishes, schedules, restores, archives, stores or asks for a secret, or enables or approves anything. Its task holds
the platform's facts (the open items, the allowlist, the step kinds, known gaps and what the MCP catalog offers for an
item) and, in a separate block marked as data that must not be followed, everything that came from the file: the
draft, the agents' instructions, the report and the open nodes' parameters (with credential fields, secret shapes,
addresses, webhook paths and long opaque strings removed; pattern detection is incomplete). An input default you chose
from the file (an e-mail address) is left out.

**What it may save.** A new draft revision of that workflow, compiled against the allowlist like any Architect save.
It cannot add a secret the draft or the report does not name, build a secret name at run time, or send a secret
anywhere it was not going; it cannot overwrite a change somebody made while it worked. The draft as imported is kept
for comparison. Nothing is published: you review the diff, including anything the new draft would newly reach, and
publish yourself.

**Outcomes**, one per item, checked by the platform against the saved draft (a step reported as resolved that is
still there is not):

| Outcome | Means |
|---|---|
| Resolved | replaced in the draft: an `http.request` step, an agent step with an existing agent, a built-in tool, an `mcp_tool` step on a server of the tenant, a sub-workflow or a fixed reference |
| Needs a person | a secret, a connected account, a grant or a decision, with the route: an MCP server of the tenant or the catalog, an account to connect, a request step |
| Not possible yet | no route inside the tenant's reach: the platform gap, and a tool proposal |

A step or an agent that uses an MCP server the workflow was not granted waits for a person: the publish card names the
server and an admin approves it.

**Tool proposals.** For something that does not exist, the Architect describes the tool: name, purpose, input and
output schema, authentication, side effects, the nodes it replaces, the declared gap and the alternatives it rejected.
A proposal is text: nothing is built, installed, enabled or sent. **Copy as issue** puts it on your clipboard as
Markdown. When the tenant already has a route for the item's service (an enabled MCP server, a catalog entry or an
account provider), the item is answered with that route instead.

**Complete the import.** With the checkbox (`complete: true`), the Architect may also install an MCP server from the
catalog. Each install is an [approval card](../guides/approvals.md) that a person decides. It still connects no server
by URL, switches none on or off and grants no tool.

Imports made before this existed keep no copy of the draft as written: the comparison then starts at the draft as it
was when the Architect was first asked, and the open nodes' parameters are not available to it.

## After importing

1. Open the draft: replace every open item, yourself or [with the Architect](#ask-the-architect).
2. Choose the server of each `mcp_tool` step, and check its arguments.
3. Read the agents' instructions: they came from the file.
4. Store the secrets you did not save, and set up the connections the report names.
5. Publish each agent, then the workflow, and add the schedule or [webhook trigger](../webhooks.md) it suggests.
