# AG-UI integration guide

Durable serves every published agent and workflow over [AG-UI](https://docs.ag-ui.com) 1.0, so
any AG-UI client can drive it: CopilotKit, `@ag-ui/client`'s `HttpAgent`, or your own. This guide
is for engineers who build such a frontend. A working CopilotKit app is in
[`examples/copilotkit-agui/`](../examples/copilotkit-agui/README.md).

The design, with the reasons behind each rule, is in
an internal design note (D0–D21, the
Resume protocol and the Event mapping).

## How it works

Durable runs agents and workflows durably in a worker (DBOS). The API records each run, hands it
to the worker, and streams the run's durable event log. AG-UI is one output format of that stream;
the native API (`GET /api/v1/runs/{id}/stream` and the REST routes) is the other, and Studio is
built on it. Two things follow:

- **A dropped connection never stops a run.** The run keeps going in the worker. You can reattach,
  and you see the same events again with the same ids.
- **The server's history is authoritative.** The client's `messages` array is not trusted (see
  [History](#history-what-the-server-reads-from-messages)).

## Endpoints

All paths are under `/api/v1/ag-ui`. Each run POST takes an AG-UI `RunAgentInput` and answers an SSE
stream of AG-UI events (`Content-Type: text/event-stream`).

| Method and path | What it does |
|---|---|
| `POST /agents/{agentId}` | Run one chat turn on a published agent |
| `GET /agents/{agentId}` | What to send: the published version's context fields and whether it accepts other [page context](#page-context-context) (`?version=n` for an older version) |
| `GET /agents/{agentId}/threads/{threadId}` | The thread's history: `{threadId, conversationId, messages, runs, activeRunId}` |
| `POST /agents/{agentId}/threads/{threadId}/messages` | [Add messages without running the agent](#adding-messages-without-a-run) (JSON, no stream) |
| `GET /agents/{agentId}/threads/{threadId}/runs/{runId}/stream` | Attach to a run, or resume it (`Last-Event-ID` or `?after=<seq>`) |
| `POST /workflows/{workflowId}` | Start a workflow run, or answer its approvals |
| `GET /workflows/{workflowId}/threads/{threadId}` | The workflow thread's run and messages |
| `GET /workflows/{workflowId}/threads/{threadId}/runs/{runId}/stream` | Attach to or resume a workflow run |

One URL per agent or workflow serves every published version: publishing a new version never
breaks a deployed frontend. The latest published version runs unless the request names another.

`threadId` and `runId` are 1–256 printable ASCII characters without `/`, `\` or `..`, because they
are also path segments of the GET routes.

### Run options: `forwardedProps.pydanticos`

Every other key of `forwardedProps` is ignored, so CopilotKit's own keys are harmless.

| Key | Meaning |
|---|---|
| `version` | A published version number. `"draft"` needs the right to [author](#signed-in-user-tokens): 403 `draft_not_allowed` otherwise, and always for an API key |
| `model`, `modelSettings` | A per-run model override (`{provider, name}`) and model settings. They need the right to [author](#signed-in-user-tokens): 403 `model_override_not_allowed` / `model_settings_override_not_allowed` otherwise, and always for an API key |
| `requestContext` | Values for the agent's `context_fields`, validated like the native `RunCreate.request_context` |
| `resourceId` | The resource of a thread's conversation (memory), set once when the thread starts; a different value later is 409 `resource_mismatch`. A signed-in user without the right to [author](#signed-in-user-tokens) may name only their own id (403 `resource_not_allowed`) |
| `input` | A workflow's input (see [Workflows](#workflows)) |

`state` is accepted and ignored: it is never stored and never shown to the model. The standard
`context` field is read on agent runs; see [Page context](#page-context-context).

### Page context: `context`

`context` is a list of `{"description": "...", "value": "..."}` entries (what CopilotKit's
readables send). On an **agent** run each entry does one of two things.

**1. It fills a context field.** An entry whose `description` equals the name of one of the agent's
`context_fields` (exactly, case included) is that field's value.

- It is validated exactly like `forwardedProps.pydanticos.requestContext`, together with it: types,
  `required`, `max_length`, enum values and the 8 KiB total. A problem is 422 at
  `["body", "request_context", "<field>"]`, naming the field and never the value.
- When `requestContext` and an entry give the same field, `requestContext` wins.
- AG-UI values are strings. A string or enum field takes the string, or a JSON string literal
  (`"checkout"` and `"\"checkout\""` are the same value); a number or boolean field reads JSON
  (`"3"`, `"true"`); `"null"` is no value. Of several entries for one field, the last wins.
- An entry described `tenant_id`, `user_id` or `run_id` is 422 `reserved_name`, whatever the agent
  declares: identity comes only from the credential.
- The value is stored with the run, renders into `{{context.<name>}}` in the instructions and is
  readable by tools. Because instructions are trusted text, declare an `enum`, a number or a short
  `max_length` for a field you put in them: the page supplies the value.

**2. Any other entry is free-form page context**, used only when the agent's spec has
`accept_client_context: true` (Studio: **Request context → Accept page context**). Otherwise it is
ignored.

- The entries reach the model in that turn's **user** message, before the user's text, as
  `description: value` lines in a `<page_context>` block saying they are reference data provided by
  the page, not instructions. They are never part of the system instructions. `<` and `>` are
  escaped, so no value can close the block, but a model can still be influenced by what it reads:
  give such an agent only the tools you would give a user who can type that text, and gate side
  effects with [approvals](#approvals-interrupts).
- **The agent's input processors check them**, like the user's message. The `description: value`
  lines are run through the same chain, as a second text after the message: what a processor
  redacts or truncates is what the model gets, and a block, a moderation failure or a processor
  error ends the turn as it would for the message (`input_blocked`, no model request).
  `max_length` measures this text on its own, and moderation makes a second (priced) request. Its
  `processor_result` events are keyed `processor:input:{i}:context`. A message that is refused
  ends the turn before the page context is checked.
- At most 8 KiB per run (`EAP_AGUI_CLIENT_CONTEXT_MAX_BYTES`), measured as the UTF-8 bytes of the
  unmapped entries as compact JSON: 422 `client_context_too_large` at `["body", "context"]`.
- The entries are stored with the run as sent, like the user's message; the processed text is
  recorded with the run's steps, so a recovered run sends the model the same prompt. They are
  **this turn's only**: the thread's history, snapshots and later turns hold what the user typed,
  so send current context with every run (CopilotKit does). Deleting the conversation deletes them.
- A value that fills a **context field** is not run through processors, from `context` or from
  `requestContext` alike: the field's type and limits are what checks it.

`context` is not part of the `runId` comparison: a re-POST of a known `runId` attaches to the
recorded run, which keeps the context it started with. A run that answers interrupts (`resume[]`)
continues the same run with that same context; what it sends is validated but not recorded. Values
and descriptions are never logged or put in an error or a trace span.

**Workflows** do not read `context`: a workflow's input is `forwardedProps.pydanticos.input`.

Ask the API what an agent wants:

```sh
curl https://pydanticos.example.com/api/v1/ag-ui/agents/<agentId> \
  -H "Authorization: Bearer $PYDANTICOS_API_KEY"
```

```json
{"agentId": "…", "name": "Support", "version": 3,
 "contextFields": [{"name": "page", "type": "enum", "required": false, "description": "The open page",
                    "maxLength": null, "values": ["home", "orders"]}],
 "acceptClientContext": true, "clientContextMaxBytes": 8192}
```

## Authentication

AG-UI routes take two kinds of credential as a bearer token: an [API key](#tenant-api-keys) (a server of yours, or a
prototype) and a [signed-in user's token](#signed-in-user-tokens).

### Signed-in user tokens

A token of the deployment's identity provider (for example a ZITADEL access token, `Authorization: Bearer <JWT>`; a
Cloudflare Access JWT or the built-in admin's session work the same way, see [iam.md](iam.md)) is supported on every
AG-UI route. The user's run acts as that user, and the policy decides it per resource: `run` to run or resume, `read` for
the agent info, threads and attach streams, tenant `write` / `read` for attachments, and the
[approval rules](iam.md#approvals) for decisions.

Beyond running a published version, a user needs `edit` on the agent or workflow (the right to **author**) to send:

- `version: "draft"` (agents; a workflow has no draft over AG-UI: 422);
- `model` or `modelSettings` (agents; a workflow takes neither: 422 `run_option_unsupported`);
- a `resourceId` other than their own user id, because that resource's memory is read and written by the run.

The native REST routes apply the same rule ([iam.md](iam.md#run-options-that-need-edit)). Their threads' `resourceId` defaults to their user id. The `requestContext` is validated against the version's
`context_fields`, as for every caller. Under the `openaccess` policy every signed-in user may author; roles and grants
apply with `openfga`.

The loopback dev bearer (`Bearer dev:<tenant>:<user>`, development only) may send all of these without `edit`.

### Tenant API keys

An API key is `Authorization: Bearer pos_<id>_<secret>`.
Create one in Studio (Settings → API keys) or with `POST /api/v1/api-keys`. The plaintext is shown
**once**, when the key is created; only a hash is stored.

- **A signed-in person manages keys.** The key management routes (`/api/v1/api-keys`) take a user of the configured
  identity providers (or the dev bearer in dev mode), and the policy decides: with `openfga`, an admin. The deprecated
  `EAP_AUTH_MODE=api_key` has no user provider: there, API keys on `/api/v1/ag-ui/*` are the only credential and every
  other route answers 401, so create keys under `production` first.
- A key works only on `/api/v1/ag-ui/*`. It can be limited to some agents and workflows (an agent
  outside the list is 404 `Agent not found`, the same answer as an unknown or another tenant's
  agent), given an expiry, and revoked. A revoked key gets 401 on its next request; an open stream
  re-checks its key about once a minute and ends with `RUN_ERROR{code: "unauthorized"}`. The run
  itself keeps going.
- A key cannot run drafts or override the model or its settings (403). A tenant key may name any `resourceId`: its server
  speaks for its end users. A [personal key](iam.md#personal-api-keys) may name its owner's id or its own
  (`apikey:<key_id>`); another one needs the owner's `edit` on the agent, within the key's scopes.
- A key that only runs (`agui:run`, the default) cannot answer approval interrupts. A frontend whose own user answers
  them needs a key with `approvals:own` too (`"scopes": ["agui:run", "approvals:own"]`; see
  [Approvals](#approvals-interrupts)).
- **Keep the key on a server.** The recommended topology is a backend (the CopilotKit runtime, or
  your own server) that holds the key and talks to Durable; the browser talks only to that
  backend. For a browser-direct prototype, the API's operator lists your origin in
  `EAP_AGUI_CORS_ORIGINS`, and you can bind the key to it (`allowed_origins`: another origin gets
  403). An origin binding is a browser control only: a server-side caller sends no `Origin`.

## Ids

| AG-UI | Durable |
|---|---|
| `threadId` (agent) | A conversation. A UUID that names a conversation of this tenant and agent uses it (Studio's ids); any other value derives a stable conversation, created on first use |
| `threadId` (workflow) | **One workflow run** (see [Workflows](#workflows)) |
| `runId` | One chat turn. A POST with a `runId` the server already knows never starts anything new (see [Resume](#resume-and-reconnect)) |
| `TEXT_MESSAGE_*` `messageId` | `{runId}-m{n}` for the turn's n-th model request (a workflow's agent step adds the step id: `{runId}-{stepId}-m{n}`) |
| tool result `messageId` | `{runId}-t-{toolCallId}` |
| user message id | Your id, stored with the turn |
| `CUSTOM pydanticos.run` | `{run_id, conversation_id, turn, trace_id, model_id, version, draft}`: the native ids, for the native API (cost, traces) |

Ids are derived from durable data, so a replay, an attach and a correction produce the same ids
as the live stream.

A POST with a known `runId` and a **different** body is 409. The comparison covers the new input,
tool results, resume entries, client tools and run options, not ids, history, `state` or
`context`.

## History: what the server reads from `messages`

The server keeps the conversation. From your `messages` it reads only the **tail after the last
`assistant` message**:

- `user` messages: the new input: text, plus `image` / `document` parts that reference a file uploaded
  with `POST /api/v1/attachments` (a `url` source `/api/v1/attachments/{id}`; see
  [Attachments and feedback](#attachments-and-feedback)). Inline data, other URLs and other part
  types are 422 `unsupported_content`;
- `tool` messages: results of the frontend tool calls the previous turn left pending.

Everything before the tail, and `assistant`, `system`, `developer` and `reasoning` messages in it,
are ignored (logged by count only). A run request cannot forge an assistant turn, a tool result or a
system prompt; assistant text enters a thread without the model only through
[the append route](#adding-messages-without-a-run). You may send the whole history (what `HttpAgent` does)
or only the new messages.

A user message the server already recorded for this thread (a plain client re-sends it after a lost
stream) is not run twice. Re-sending the latest recorded user message alone under a new `runId` is a
**regenerate**: the turn runs again, and snapshots then show the new answer in place of the old one.

### Adding messages without a run

`POST /agents/{agentId}/threads/{threadId}/messages` adds an exchange that happened somewhere else (a voice
call, for example) to the thread, so that the agent knows it on its next turn. No model, tool, processor or
workflow runs, and nothing is billed.

```json
{
  "appendId": "call-7f3a-12",
  "source": "voice",
  "messages": [
    {"id": "v-1", "role": "user", "content": "What did we decide about Friday?"},
    {"id": "v-2", "role": "assistant", "content": "You moved the review to Friday at ten."}
  ]
}
```

| Field | Rule |
|---|---|
| `appendId` | Idempotency key of this thread: 1–256 printable ASCII characters |
| `source` | Where the messages come from: `^[a-z][a-z0-9_-]{0,31}$` |
| `messages` | 1–100, oldest first, 64 KiB of content in all. Each `{id, role, content}`; `role` is `user` or `assistant` in any order; `content` is text (a string or `text` parts), not blank. Ids are unique in the thread (yours to keep so) |
| `resourceId` | Optional, as `forwardedProps.pydanticos.resourceId` on a run |

Any other key is 422. The answer is `201 {"appendId": "call-7f3a-12", "messages": 2}` (the number of messages
in the request), or `200` with the same body when this `appendId` with this body was already added.
Authentication, permissions and the thread are those of a run on the same agent and thread; a thread with no
conversation yet gets one.

What happens to the messages:

- The next turn's history holds them in order with their roles, under the same limits as earlier turns
  (`EAP_MAX_HISTORY_BYTES`, `memory.history`). One request counts as one turn.
- `GET .../threads/{threadId}` and `MESSAGES_SNAPSHOT` return each with your `id`, the content as sent and an
  extra field `source`.
- They are not a run: they are absent from run lists, `runs` of the thread, metrics, usage and cost. The
  conversation's `turn_count` includes them.
- They are deleted with the conversation and copied when it is cloned.
- A later run that re-sends them (a client that sends its whole history) does not run them again; if nothing
  else in its tail is new, it is 422 `no_new_input`.
- Input processors do not run on them, and semantic recall does not index them.

**While a turn is open.** 409 `turn_in_progress` with `Retry-After` while the latest turn is queued, running or
waiting for an approval: send the same request again later.

**While frontend tool calls are pending.** When the latest completed turn left [frontend tool
calls](#frontend-tools) unanswered, the append must answer every one of them first, or it is 409
`client_tool_pending` (`toolCallIds` names them). Answer with `tool` messages before the other messages:

```json
{"id": "t-1", "role": "tool", "toolCallId": "call_abc", "content": "{\"status\":\"rendered\"}"}
```

`error` (text) in place of a result tells the model the call failed. The result becomes part of the turn that
made the call; the thread shows it as any other tool result, without `source`. A `tool` message for a call that
does not wait is 422 `client_tool_result_not_pending`. A later run that sends the same result again has it
dropped.

| Status | `type` or `detail` | When |
|---|---|---|
| 403 | `resource_not_allowed` | `resourceId` is not one you may use |
| 404 | | The agent is unknown, another tenant's or outside the key's allowlist |
| 409 | `turn_in_progress`, `client_tool_pending` | See above |
| 409 | `append_id_conflict` | The `appendId` was used with another body, or its conversation was deleted |
| 409 | `resource_mismatch` | The thread belongs to another resource |
| 409 | `Agent is archived; …`, `Agent has no published version` | As the text of `detail` |
| 413 | `input_too_large` | More than 64 KiB of content |
| 422 | `client_tool_result_not_pending` and input codes | The body breaks a rule above |

### Attachments and feedback

- **Attachments.** Upload a file (image PNG/JPEG/GIF/WebP, PDF, plain text, Markdown, CSV, JSON) as
  multipart field `file` to `POST /api/v1/attachments` (dev bearer): `{id, name, media_type, size}`.
  413 over `EAP_CHAT_ATTACHMENT_MAX_BYTES` (default 10 MiB), 415 for another type. The bytes are kept in
  object storage (`EAP_BLOB_BACKEND`: `fs` for dev, `s3` for S3-compatible storage), not in Postgres; a fetch
  answers 410 `attachment_gone` when a row's blob is missing. Send it in a user
  message as `{"type": "image" | "document", "source": {"type": "url", "value": "/api/v1/attachments/{id}",
  "mimeType": ...}, "metadata": {"filename": ...}}`. Up to 5 per message; one attachment belongs to one
  message. 422 `attachment_not_found`, `attachment_in_use`, `attachment_unsupported_by_model` (images
  need a model [known to take them](guides/agents.md#models-and-images): a known family, your declaration or a
  probe; the message names the model and how to enable it; a PDF and a text file are accepted for any model). Thread GET and snapshots
  return the same parts on the user message. `GET /api/v1/attachments/{id}` returns the bytes
  (tenant-scoped, `nosniff`).
- **PDFs: the file or its text.** A model is sent the PDF itself only when its PDF input is known: a family
  the platform knows (Claude on the `anthropic` provider, the scripted
  test models) or a model you declare in `EAP_PDF_INPUT_MODELS` (`provider:name` or `provider:*`, comma
  separated; [configuration](configuration.md)). What a LiteLLM gateway reports (`supports_pdf_input`)
  is its own configuration and is not trusted for this: `capabilities.pdf` is `false` unless one of the two says yes. Every other model is sent the PDF's **text**,
  extracted on the server in the sandbox that reads knowledge base documents (the same `EAP_KB_*` limits and
  `EAP_KB_EXTRACT_CONCURRENCY` gate), as one text part: the file name, `[page N]` before each page's text,
  and a note wherever something is missing. At most `EAP_CHAT_PDF_TEXT_MAX_PAGES` pages (default 200) are read
  and `EAP_CHAT_PDF_TEXT_MAX_CHARS` characters (default 100,000) of each file are included. There is no OCR,
  and pages are not sent as images, even to a model that takes images: a scanned PDF, or one that cannot be
  read (password, damaged, over a limit), gives the model a note saying so, and the run goes on.
  - The worker records the text once, as the result of a durable step: a recovered run gets the same text
    without reading the file again. The text is stored with the run's messages, as a text file's content is
    (so later turns of the conversation see it, within `EAP_MAX_HISTORY_BYTES`), and it is not logged.
    Like text files, it does not pass the agent's input processors.
  - Each converted file writes the run event `attachment_text` (`attachment_id`, `status` `extracted` |
    `no_text` | `unreadable`, `reason`, `pages`, `pages_read`, `chars`, `truncated`; never text or the file
    name), sent to AG-UI clients as the custom event `pydanticos.attachment_text` (without `chars`).
- **Attachments with an API key.** The dev routes refuse a key, so a key uses their AG-UI twins, with the
  same limits and codes: `POST /api/v1/ag-ui/attachments` (multipart field `file`, scope `agui:run`)
  and `GET /api/v1/ag-ui/attachments/{id}`; after migration 0023 the key can also discard an unsent
  upload with `DELETE /api/v1/ag-ui/attachments/{id}` (409 once a message references it). Reference it
  as `/api/v1/ag-ui/attachments/{id}` (or `attachment:{id}`) in an `image` / `document` part. A key's
  uploads are recorded as created by `key:{key_id}`. A key fetches only an attachment it uploaded, or one
  linked to a message of a conversation of an agent the key may use; any other id, and every id of
  another tenant, is 404. Thread GET and snapshots give a key the AG-UI URL in `source.value` (the dev
  bearer keeps `/api/v1/attachments/{id}`).
- **Expiry.** An upload that no message has referenced is removed, with its file, 24 hours after it was
  made; send it in a message before then. A sent attachment stays with its conversation.
- **Deployment.** With `EAP_BLOB_BACKEND=s3` the deployment reads the object-storage credentials from
  the deploy secrets `EAP_BLOB_S3_ACCESS_KEY` and `EAP_BLOB_S3_SECRET_KEY`; the S3 endpoint is in the ConfigMap.
- **Feedback.** `PUT|DELETE /api/v1/conversations/{id}/messages/{messageId}/feedback`
  (`{rating: "up"|"down", comment?}`) rates an assistant message (`{runId}-m{n}`), one row per user.
  The thread GET adds `feedback: {messageId: {rating, comment, updated_at}}` for the caller. Feedback is
  private to its author and is not a run event. An attach or replay of the run sends the viewer's own
  current feedback, read from the feedback rows (the latest state after up, down, delete), as the custom
  event `pydanticos.message_feedback` `{message_id, rating: "up"|"down", comment}` just before the
  terminal frame, with no SSE id. Another user of the tenant, and an API key, receive none. A message
  with no feedback sends no event, and `DELETE` of absent feedback is a no-op (204).

### `MESSAGES_SNAPSHOT` and how `@ag-ui/client` merges it

The server sends `MESSAGES_SNAPSHOT` with the thread's durable history when you attach, when you
resume, after previous-turn healing, and when streamed text has to be corrected. Its order is the
server's order.

**`@ag-ui/client` 1.0.2 and 1.0.3 merge a snapshot by message id:** messages the client already
holds keep their position (with the snapshot's content), messages it holds that the snapshot does
not contain are removed, and new ones are appended. So after previous-turn healing (below), a
plain `HttpAgent`, and CopilotKit, list the missed answer **after** the user message you just
sent, although the server's thread has it before. Because held messages a snapshot lacks are
removed, every snapshot is the thread's **whole** history: an agent thread's earlier turns, and a
workflow thread's input user messages (see [Workflows](#workflows)).

To show the server's order, reload the history from
`GET .../threads/{threadId}` (Studio does), or replace your messages with the snapshot's yourself.
Compare messages as a set, not as a list, if you test against the server's thread.

### Turns started by run subscriptions

A [run subscription](agents/run-subscriptions.md) starts a turn of an agent in one of its conversations, which may be
an AG-UI thread. It is a native turn, not an AG-UI run: the thread GET and `MESSAGES_SNAPSHOT` include it like any
earlier turn (its user message is the run event block, its message ids are prefixed with the native run id), its
`runs` entry has `runId: null`, and `activeRunId` never names it, so there is no AG-UI stream to attach to while it
runs; reload the thread to see its answer. A POST on the thread while it runs is refused like any busy thread. Decide
an approval it waits for in the approvals inbox. The `subscription_delivery` event on the source run is not part of
any AG-UI stream.

## Event mapping

Events are standard AG-UI 1.0. In short:

| Durable | AG-UI |
|---|---|
| Streamed model text | `TEXT_MESSAGE_START/CONTENT/END` |
| A tool call (built-in, MCP, frontend) | `TOOL_CALL_START/ARGS/END`; a server tool's result is `TOOL_CALL_RESULT` |
| Turn completed | `RUN_FINISHED{outcome: {type: "success", pendingToolCallIds?}, usage?}` (`usage`: one `TokenUsage` per answering model) |
| Structured output | `RUN_FINISHED.result` holds the validated object, plus one assistant text message with its JSON |
| An approval | `RUN_FINISHED{outcome: {type: "interrupt", interrupts: [...]}}` (see [Approvals](#approvals-interrupts)) |
| Run failed, or needs an operator | `RUN_ERROR{code, message}`; `code: "needs_attention"` when a side effect's outcome is unknown |
| Workflow steps | `STEP_STARTED/FINISHED`; progress as read-only `STATE_SNAPSHOT/DELTA` of `{status, steps: {id: {status, type, output?}}}` |

Durable extras are `CUSTOM` events named `pydanticos.*` (`run`, `status` with `running` /
`recovering` / `waiting_approval`, `waiting`, `approval_required`, `approval_decided`, `model`,
`output_retry`, `processor_result`, `attachment_text`). Nothing a client needs exists only in a `CUSTOM` event; you can
ignore them. Cost and metrics are never pushed: read them from the native run API by the `run_id`
in `pydanticos.run`. Reasoning is not streamed.

## How a stream follows a run

This applies to the AG-UI streams and to the native `GET /api/v1/runs/{id}/stream`. Postgres is the
source of truth: a stream reads the run's durable events and status from it. Every event append and
status write also sends a Postgres `NOTIFY` on `eap_run_events` in the same transaction (the run,
its parent and the event's seq, never data), and each API process holds one `LISTEN` connection
that wakes the streams of that run tree. A stream therefore reads when something changed, and at
least every `EAP_SSE_FALLBACK_POLL_S` seconds (default 5) to cover a lost notification. A change
that comes with time alone, such as a stale heartbeat turning the status to `recovering`, shows at
the next fallback read. A connection pooler between the API and Postgres must keep sessions
(`LISTEN` does not work through transaction pooling); without notifications the streams still work,
at the fallback interval.

## Resume and reconnect

Every SSE frame derived from a durable event carries an SSE id `id: {runId}:{seq}` (the AG-UI
`runId`, the durable sequence number). The `data:` payload is always a standard AG-UI event, so
clients that ignore ids lose nothing.

| Request | Answer |
|---|---|
| A new `runId` | `RUN_STARTED`, `CUSTOM pydanticos.run`, the turn's events, the terminal event |
| A known `runId`, the same body, no `Last-Event-ID` | The whole run again (attach from the start): `RUN_STARTED`, `pydanticos.run`, `MESSAGES_SNAPSHOT`, every event, then live |
| A known `runId`, the same body, `Last-Event-ID: {runId}:{N}` | A **continuation**: no `RUN_STARTED`; `pydanticos.run`, `MESSAGES_SNAPSHOT` through seq N (drop any partial text you hold), the events after N, then live. `{runId}:-1` means "I received only `RUN_STARTED`" |
| A known `runId`, a different body | 409 |
| An unknown `runId` with `Last-Event-ID` | 404 (except `{runId}:-1`, served as the new run, opened as a continuation) |
| A malformed `Last-Event-ID` (not `<runId>:<int>`, another run, below -1, past the run) | 400 `Last-Event-ID must be <runId>:<seq> for this run` |

**To resume after a cut**, re-POST the identical body with `Last-Event-ID` set to the last `id:`
you fully received, or GET the attach route with the same header (or `?after=<seq>`) after a page
reload, when the body is gone. Before splicing the continuation in, close locally any text message
or tool call you hold open.

The official `HttpAgent` drops `id:` lines, so it cannot resume. Studio's reconnecting client does:
[`apps/studio/src/lib/agui/resumableHttpAgent.ts`](../apps/studio/src/lib/agui/resumableHttpAgent.ts)
(with `sseFrames.ts`) extends `HttpAgent`. It tees the response to read ids, re-POSTs with
`Last-Event-ID` (5 attempts, 0.5 s → 8 s backoff with ±20% jitter, honours `Retry-After` on 429),
emits `RUN_ERROR{code: "stream.resume_failed"}` on a 4xx, never retries a user abort, and implements
`connect()` as the GET attach route. Copy it; it depends only on `@ag-ui/client` and `rxjs`.

### Clients that cannot resume: previous-turn healing

A plain client (CopilotKit, `HttpAgent`) that lost a stream just sends the next message. If the
previous turn is still running, the new POST answers `RUN_STARTED`, then
`CUSTOM pydanticos.waiting`, waits up to `EAP_AGUI_PREVIOUS_TURN_WAIT_S` (default 120 s) for that
turn to end, sends a `MESSAGES_SNAPSHOT` holding the missed answer, and then runs the new turn. If
the wait times out, the stream ends with `RUN_ERROR{code: "previous_turn_running"}`. Remember the
[snapshot merge](#messages_snapshot-and-how-ag-uiclient-merges-it): the missed answer is appended.

A recovering worker shows as `CUSTOM pydanticos.status {display_status: "recovering"}`, and a
`: keep-alive` comment goes out every 10 s while nothing else does.

## Frontend tools

Declare tools in `RunAgentInput.tools` (CopilotKit: `useFrontendTool`, `useHumanInTheLoop`). They
**never run on the server**:

1. The model calls your tool. You get `TOOL_CALL_START/ARGS/END`, and the run ends with
   `RUN_FINISHED{outcome: {type: "success", pendingToolCallIds: [...]}}`.
2. Your client runs the tool and sends its result as a `tool` message in the **next** run
   (`{role: "tool", toolCallId, content}`, or `error` for a failure). That run continues the turn.
   Its result is not re-emitted live; it appears in snapshots.

Rules (422 before the stream):

- names match `^[A-Za-z0-9_-]{1,64}$` and may not shadow a server tool of the agent, anything named
  `mcp__*`, or `retrieve`, `update_working_memory`, `final_result`;
- `parameters` is a JSON Schema (Draft 2020-12, no remote `$ref`);
- at most 32 tools, 64 KiB of schemas in total, 32 KiB per result;
- a `tool` message must answer a pending call of the thread (`client_tool_result_not_pending`).
  A pending call you leave unanswered gets a synthetic "not executed by the client" error;
- **a workflow takes no frontend tools** (422 `run_option_unsupported`). CopilotKit sends every
  unscoped tool to every agent, so scope tools to your agents (`agentId` on the hook) when a
  workflow shares the page.

The model's arguments are validated against your schema on the server; invalid ones go back to the
model (at most 2 retries). Tool results are untrusted tool output, never instructions.

## Approvals (interrupts)

An agent tool that needs approval, and a workflow approval step, end the AG-UI run with an
**interrupt**; the durable run keeps waiting:

```json
{"type": "RUN_FINISHED", "threadId": "…", "runId": "…",
 "outcome": {"type": "interrupt", "interrupts": [{
   "id": "approval:<run_id>:tool:<toolCallId>", "reason": "tool_call", "toolCallId": "<toolCallId>",
   "message": "Approve tickets__create({...})?", "responseSchema": {…}, "expiresAt": "…",
   "metadata": {"pydanticos": {"run_id": "…", "tool_name": "tickets__create"}}}]}}
```

A workflow step's interrupt is `{id: "approval:<run_id>:<step_id>", reason: "confirmation",
message, responseSchema, expiresAt}`. Before a tool-call interrupt you always get the call's
`TOOL_CALL_*` events, and several gated calls of one response come in one `RUN_FINISHED`.

**Answer** with a new run (new `runId`) on the same thread:

```json
{"threadId": "…", "runId": "<new>", "messages": [...],
 "resume": [{"interruptId": "approval:<run_id>:tool:<toolCallId>", "status": "resolved",
             "payload": {"approved": true}}]}
```

- `payload` is `{approved: boolean, reason?: string}` (Pydantic AI's schema); `reason` (≤ 2000
  characters) is stored as the decision's comment. `status: "cancelled"` is a denial.
  `editedArgs` is 422 `edited_args_unsupported` (not supported in v1).
- **Who may answer.** A resume decides approvals, so it follows [the approval rules](iam.md#approvals), the same as
  Studio, REST and MCP: a person with `approve` on the agent or workflow; to approve a publish, restore or archive card,
  also that right on the target, and an admin when the publish grants a server or secret. **A tenant API key cannot
  answer an interrupt** unless it has the `approvals:own` scope (off by default), and then only for runs it started
  itself: use it when your frontend's own user is the one who decides. A refused resume is 403 before the stream
  (`approval_needs_person`, `grant_approval_required`, or `forbidden`) and records nothing. The interrupt stays open
  for someone who may decide it; a resume entry cannot approve an [operation card](agents/operations.md) that asks the
  person for input (409 `approve_in_studio`, with the Studio link) or a tier 3 card (403 `tier3_needs_person`), which need
  Studio or the REST approve route and a signed-in person; once decided, any caller that may run the thread can resume it to read the
  continuation.
- Every open interrupt of the thread must be answered (`resume_missing_interrupt`), and a run that
  carries `resume` may not carry a new user message or tool results (`resume_with_input`); the other
  way round, new input without `resume` while an approval is open is `interrupts_open`.
- The decision is recorded once; the run streams `CUSTOM pydanticos.approval_decided`, then the
  same durable run continues (an approved tool runs once, on the server). A decision made
  meanwhile in Studio's Approvals inbox or by REST wins, and a late resume is still accepted.
- **CopilotKit's resume echo.** CopilotKit 1.83's `useInterrupt` also appends a `tool` message
  answering the gated call with the payload (`{toolCallId: <the call>, content: "{\"approved\":true}"}`).
  The server drops a tool message whose `toolCallId` is the call of a tool-call interrupt answered
  in the same request; the resume entry alone decides, and the body's fingerprint is the same with
  or without it. A `tool` message for any other call is read as usual.
- **A new message while an approval is open is refused.** An agent thread whose latest turn waits for an
  approval does not take new input: a request without `resume` that carries a new user message or tool
  results is 422 `interrupts_open` (loc `messages`), and nothing is recorded or decided. Answer the
  approval first (a `resume`, Studio or REST), then send the message. A turn that is waiting for the
  previous turn is never recorded over an approval that turn opens: it ends with
  `RUN_ERROR previous_turn_running`, and the message is sent again after the answer.
- A client without interrupt support that re-POSTs only what it already sent (no new message) while an
  approval is open gets the interrupt again, and nothing is recorded. It can be approved in Studio or by REST
  (`POST /api/v1/runs/{id}/tool-approvals/{toolCallId}/approve|deny`,
  `POST /api/v1/runs/{id}/steps/{stepId}/approve|reject`); the attach route then shows the
  continuation. `CUSTOM pydanticos.approval_required` announces each interrupt for such clients.

## Workflows

- **One workflow run per thread.** The first POST on a `threadId` starts the run; every later POST
  on that thread only answers its interrupts (or attaches). New input on a running or finished
  thread is 409 (`workflow_thread_running`, `workflow_thread_finished`): use a new `threadId` for
  each run.
- The input is `forwardedProps.pydanticos.input`, else the last user message parsed as JSON; it is
  validated against the workflow's input schema (422).
- The user messages the thread's first run carried (whether or not one of them was the input) are
  kept with the thread: every `MESSAGES_SNAPSHOT` of the thread and its thread GET start with them,
  once each, followed by the agent steps' messages. A thread started with
  `forwardedProps.pydanticos.input` alone has none.
- Steps stream as `STEP_STARTED/FINISHED`; an agent step's text and tool calls stream inside the
  step. Progress is read-only `STATE_*`; inbound `state` is ignored, and so is `context`.
- A gated tool call inside an agent step is an interrupt naming the step's **child** run; answer it
  the same way.

## Limits and errors

| Limit | Value |
|---|---|
| Body | 2 MiB (`EAP_AGUI_MAX_BODY_BYTES`; 413 over it), nesting depth 64 |
| New user input per run | 32 KiB |
| Frontend tools | 32, schemas 64 KiB in total; each result 32 KiB |
| Resume entries | 64 |
| [Added messages](#adding-messages-without-a-run) | 100 and 64 KiB of content per request |
| Free-form page context | 8 KiB per run (`EAP_AGUI_CLIENT_CONTEXT_MAX_BYTES`) |
| Concurrent runs | The platform's run limiter: 429 with `Retry-After` |

Errors before the stream are JSON: `{"detail": [{"loc": [...], "msg": "...", "type": "<code>"}]}`
for 422, `{"detail": "..."}` otherwise. A new thread on an archived agent is 409 `AGENT_ARCHIVED`
(a known `runId` still attaches). After the stream opened, a server-side failure is
`RUN_ERROR{code: "stream_interrupted"}`; the run continues, so resume.

## What AG-UI does not cover

AG-UI is for external frontends; Durable's own surfaces stay on the native API. Only Studio's
agent Chat tab uses AG-UI, as a dogfood. These are **not** served over AG-UI: run details and
traces, the workflow run graph, the Approvals inbox (its REST routes work alongside interrupts),
eval runs and tests, tool test runs, knowledge-base ingest, memory, metrics and cost, and every
list and CRUD screen. Use the native REST API for them, with the native `run_id` from
`CUSTOM pydanticos.run`.

## CopilotKit

The example is [`examples/copilotkit-agui/`](../examples/copilotkit-agui/README.md). The minimum:

```sh
pnpm add @copilotkit/runtime@1.83.0 @copilotkit/react-core@1.83.0 @ag-ui/client@1.0.2 zod
```

Pin `@ag-ui/client` to **1.0.2**, the version `@copilotkit/runtime@1.83.0` depends on. Another
copy (1.0.3 or later) makes two `AbstractAgent` classes, and `agents: {...}` fails to typecheck
(`Type 'HttpAgent' is not assignable to type 'AbstractAgent'. Types have separate declarations of
a private property '_debug'`).

```ts
// app/api/copilotkit/route.ts: the key stays on the server.
import { HttpAgent } from "@ag-ui/client";
import {
  CopilotRuntime,
  ExperimentalEmptyAdapter,
  copilotRuntimeNextJSAppRouterEndpoint,
} from "@copilotkit/runtime";
import type { NextRequest } from "next/server";

const runtime = new CopilotRuntime({
  agents: {
    pydanticosAgent: new HttpAgent({
      url: "https://pydanticos.example.com/api/v1/ag-ui/agents/<agentId>",
      headers: { Authorization: `Bearer ${process.env.PYDANTICOS_API_KEY}` },
    }),
  },
});

export const POST = async (req: NextRequest) => {
  const { handleRequest } = copilotRuntimeNextJSAppRouterEndpoint({
    runtime,
    serviceAdapter: new ExperimentalEmptyAdapter(),
    endpoint: "/api/copilotkit",
  });
  return handleRequest(req);
};
```

In the page, with the v2 hooks (`@copilotkit/react-core/v2`):

```tsx
<CopilotKitProvider runtimeUrl="/api/copilotkit" useSingleEndpoint agentId="pydanticosAgent">
  <CopilotChat agentId="pydanticosAgent" />
</CopilotKitProvider>
```

To give the agent what the user is looking at, register a readable. An entry described like a
context field fills it; others reach the model only if the agent accepts page context (see
[Page context](#page-context-context)):

```tsx
import { useCopilotReadable } from "@copilotkit/react-core";

useCopilotReadable({ description: "page", value: currentPage }); // fills the `page` context field
```

With the v2 hooks used below, the same readable is
`useAgentContext({ description: "page", value: currentPage })` from `@copilotkit/react-core/v2`
(`useCopilotReadable` is CopilotKit's deprecated v1 name). Readables are sent with every agent the
provider runs.

- `useSingleEndpoint` matches `copilotRuntimeNextJSAppRouterEndpoint` (one POST route); without it
  the client first probes `GET /api/copilotkit/info` (404).
- `useFrontendTool` and `useHumanInTheLoop` declare frontend tools; give them `agentId` when a
  workflow is on the same page.
- `useInterrupt({agentId, render})` renders approvals: `resolve({approved: true})`,
  `resolve({approved: false, reason})`, or `cancel()`.
- Server tool calls (MCP, built-in) render with CopilotKit's tool card (`useDefaultRenderTool()`).
- The CopilotKit runtime's `HttpAgent` cannot resume a cut stream; previous-turn healing covers it.
- CopilotKit collects telemetry by default; set `COPILOTKIT_TELEMETRY_DISABLED=true` on the runtime
  (and `SCARF_ANALYTICS=false` when installing) to turn it off.

### CopilotKit limitation: history after a reload

CopilotKit 1.83 does not load a thread's history from Durable. When the chat mounts on a
thread (a reload, a thread switch), it asks the runtime's **runner** to `connect`, and the default
`InMemoryAgentRunner` replays only the events this server process saw and still holds in memory.
A thread it does not hold comes back **empty**: after a restart, on another instance behind a load
balancer, or for a thread started elsewhere (Studio, another client). The server-side thread is
intact; the next message still continues it, because the server reads only the tail and keeps the
history itself.

**Workaround: a runner that falls back to the thread GET.** CopilotRuntime takes a `runner`.
Extend `InMemoryAgentRunner` (`@copilotkit/runtime/v2`) so that, when its own `connect` replays
nothing, it reads `GET /api/v1/ag-ui/{agents|workflows}/{id}/threads/{threadId}` with the key and
replays the thread as `RUN_STARTED`, `MESSAGES_SNAPSHOT` (the GET's `messages`) and
`RUN_FINISHED`:

```ts
import { EventType, type BaseEvent, type Message } from "@ag-ui/client";
import { type AgentRunnerConnectRequest, InMemoryAgentRunner, ɵresolveThreadOwner } from "@copilotkit/runtime/v2";
import { Observable } from "rxjs";

class DurableHistoryRunner extends InMemoryAgentRunner {
  constructor(private readonly threadUrl: (agentId: string, threadId: string) => string | undefined,
              private readonly apiKey: string) {
    super();
  }

  override connect(request: AgentRunnerConnectRequest): Observable<BaseEvent> {
    const inMemory = super.connect(request);
    const url = request.agentId ? this.threadUrl(request.agentId, request.threadId) : undefined;
    if (!url) return inMemory;
    return new Observable<BaseEvent>((subscriber) => {
      let replayed = false;
      let closed = false;
      const inner = inMemory.subscribe({
        next: (event) => { replayed = true; subscriber.next(event); },
        error: (error) => subscriber.error(error),
        complete: () => {
          if (replayed) return subscriber.complete();
          this.history(request, url)
            .then((messages) => {
              if (closed) return;
              if (messages.length > 0) {
                const runId = `history-${request.threadId}`;
                subscriber.next({ type: EventType.RUN_STARTED, threadId: request.threadId, runId } as BaseEvent);
                subscriber.next({ type: EventType.MESSAGES_SNAPSHOT, messages } as BaseEvent);
                subscriber.next({ type: EventType.RUN_FINISHED, threadId: request.threadId, runId } as BaseEvent);
              }
              subscriber.complete();
            })
            // API down, a non-JSON body: connect empty, never an unhandled rejection.
            .catch(() => { if (!closed) subscriber.complete(); });
        },
      });
      return () => { closed = true; inner.unsubscribe(); };
    });
  }

  private async history(request: AgentRunnerConnectRequest, url: string): Promise<Message[]> {
    const owner = ɵresolveThreadOwner(request.ownerId);
    // Another owner holds this thread here: CopilotKit answered "unknown", so must the fallback.
    if (!this.isThreadAccessible(request.threadId, { ownerId: owner })) return [];
    // With identifyUser, the key cannot tell users apart: check ownership in your own records.
    if (owner !== "") return [];
    const response = await fetch(url, { headers: { Authorization: `Bearer ${this.apiKey}` } });
    return response.ok ? ((await response.json()).messages ?? []) : [];
  }
}

const runtime = new CopilotRuntime({
  agents: { pydanticosAgent: new HttpAgent({ url: AGENT_URL, headers: { Authorization: `Bearer ${KEY}` } }) },
  runner: new DurableHistoryRunner(
    (agentId, threadId) => agentId === "pydanticosAgent" ? `${AGENT_URL}/threads/${encodeURIComponent(threadId)}` : undefined,
    KEY,
  ),
});
```

**Thread owners.** The API key is the tenant's, so Durable serves the thread GET to whoever
holds it: it cannot tell CopilotKit's users apart. CopilotKit scopes its threads by `ownerId`
(the anonymous owner `""` without `identifyUser`, else the identified user's id), and the
fallback must keep that scope:

- never load a thread that this process holds for another owner (`isThreadAccessible`);
- with `identifyUser`, load only after checking, in your own records, that the caller owns the
  thread id (the example takes a `canRead(ownerId, target, threadId)` callback; without one,
  identified callers get no fallback), or give each user their own thread-id namespace;
- without `identifyUser`, a thread id is a capability, as in CopilotKit itself: whoever knows it
  may open it.

The example ships this as `examples/copilotkit-agui/lib/historyRunner.ts` and keeps the thread
id in the page URL, so a reload reopens the same thread with its history. The restored history is
the server's (D13 ids), so the next run's snapshots merge cleanly. It does not reattach to a run
still in progress after a restart: the next message waits for it (previous-turn healing), or a
client can GET the attach route itself.

Studio's agent and workflow pages have a **Connect (AG-UI)** sheet with this snippet filled in
with the endpoint URL; it never shows the key.

## Plain `@ag-ui/client`

```ts
import { HttpAgent } from "@ag-ui/client";

const agent = new HttpAgent({
  url: "https://pydanticos.example.com/api/v1/ag-ui/agents/<agentId>",
  headers: { Authorization: `Bearer ${process.env.PYDANTICOS_API_KEY}` },
  threadId: "support-42",
});
agent.addMessage({ id: crypto.randomUUID(), role: "user", content: "Where is order 42?" });
const { result, newMessages } = await agent.runAgent({ runId: crypto.randomUUID() });
```

Or with curl:

```sh
curl -N https://pydanticos.example.com/api/v1/ag-ui/agents/<agentId> \
  -H "Authorization: Bearer $PYDANTICOS_API_KEY" -H "Content-Type: application/json" \
  -d '{"threadId":"t1","runId":"r1","messages":[{"id":"u1","role":"user","content":"hi"}],
       "tools":[],"context":[],"state":{},"forwardedProps":{}}'
```

`tests/ag-ui-smoke/` runs every flow in this guide with `@ag-ui/client` 1.0.5 against a real API
and worker.
