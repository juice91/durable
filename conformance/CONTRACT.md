# What a build must provide to be tested

The conformance runner talks to a build only through HTTP, SSE, the MCP protocol of its own fake server and a few
process controls. This document is everything a build (in any language) has to offer beyond the public API:

1. [the target file](#the-target-file) that says how to reach and control it;
2. [the worker's ready line](#the-ready-line);
3. [the crash contract](#the-crash-contract);
4. [the scripted models](#the-scripted-models);
5. [the event types](#event-types) a case may assert;
6. [the fake MCP server](#the-fake-mcp-server) the build must be able to call.

The suite's cases assert what the system specification says, nothing more. The contract is the *event type* a client
sees (`run_started`, `step_failed`, ...) and the optional step id in `type:step_id`; the internal event keys of the
Python build (`step:act:call`) never appear in a case, except as crash filters (below).

## The target file

`conformance/targets/<name>.yaml`. `${NAME}` is replaced from the runner's environment when the file is read; a
variable that is not set is an error that names it.

| Field | Meaning |
| --- | --- |
| `name` | Label of the build. |
| `base_url` | The API root, for example `http://127.0.0.1:8300/api/v1`. Case paths are relative to it. |
| `auth.header`, `auth.value` | The header that signs a request in. `{tenant}` in the value is the case's fresh tenant (`conf` and 12 hex digits). The build runs a development sign-in that accepts `Bearer dev:{tenant}:alice`. |
| `env` | Environment shared by the `api` and `worker` processes. |
| `worker.command`, `worker.env`, `worker.ready_line`, `worker.cwd`, `worker.env_unset` | How to start the worker. The runner is told it is ready when `ready_line` appears in its output. `env_unset` lists variables to remove from the inherited environment. |
| `api.command`, `api.env`, `api.ready_http`, `api.cwd`, `api.env_unset` | How to start the API; ready when `ready_http` answers 200. Needed only with `restartable: all`. |
| `fake_server_allow_env` | The environment variable through which the build is told to allow the fake server's host. The runner sets it to `127.0.0.1` for the processes it starts. |
| `restartable` | What the runner may kill and restart. `worker`: only the worker (the API stays up; today's build). `all`: the API too (a single-process build restarts as one). `none`: nothing; crash and restart cases are **skipped** (never counted as passed). |

The runner owns the worker process for crash cases: it starts it in its own process group, restarts it with the crash
variables, and stops the group (SIGTERM, then SIGKILL after 10 s) when it exits or receives SIGINT or SIGTERM.

## The ready line

A worker prints `EAP_WORKER_READY` on its own line (standard output) once it serves its queue. An API that is up
while the worker restarts proves nothing, so the line, not the API's health, is how the runner knows a worker is back.

## The crash contract

A build reads these environment variables when it starts:

| Variable | Meaning |
| --- | --- |
| `EAP_CRASH_AT=<point>` | When execution reaches that point, the process exits at once with **code 137**, with no cleanup and no checkpoint (like `kill -9`). |
| `EAP_CRASH_EVENT_KEY=<glob>` | Narrows the point, where the point supports a filter (see the table), to the event key it matches (`*` and `?` wildcards). Default `*`. |
| `EAP_CRASH_MARKER=<file>` | The crash happens at most once per marker file: the process creates the file before it exits and does not crash while it exists. The runner passes a path that does not exist. |

After a crash the runner starts a clean worker with the same executor id and none of these variables. `await_crash`
fails a case unless the worker really exited with 137 within its deadline: a crash case that never crashed proves
nothing.

Required points. Each is defined by what has and has not happened when it fires.

| Point | Fires | Key filter |
| --- | --- | --- |
| `model_request` | In an agent run, after the first text delta of a model response was published, before the response is recorded. Only responses that stream text reach it. | none |
| `after_tool_call` | After an MCP tool, or a built-in tool that changes something, returned its answer and before the call is recorded as complete (the side-effect reservation stays reserved). | none for an agent run's MCP tool; the platform `retrieve` tool filters by `retrieve:offset:{n}` |
| `workflow_mid_step` | In a workflow run, after a step's `step_started` event is recorded and before the step does its work. | `step:{step_id}:started`, so `step:approve*` targets one step |
| `after_mcp_tool_call` | Inside a workflow `mcp_tool` step, after the server answered and before the result is recorded. | `step:{step_id}:call`, so `step:act:call` targets one step |

`apps/worker/src/eap_worker/crash.py` lists further points; they stay internal to the Python build until a case needs
them (adding one to this contract is a change to this document and its drift test).

Filters are written with the internal key (`step:act:call`); they are not events. A build whose keys differ maps the
same words to the same places (the step id, the phase).

## The scripted models

The suite never calls a real model. A build provides models whose provider is `test` (the agent spec's
`model: {provider: test, name: ...}`; the API runs with `EAP_ALLOWED_MODELS=test:*`). Behaviour:

- `test:echo`: any `test:` name that is not listed below. Answers `Echo: <prompt>` as a short streamed text.
- `test:first-tool`: calls the first offered tool once with `{}`, then answers.
- `test:mcp`: for agents with MCP tools. The prompt may be JSON `{"tool": <name>, "args": {...}}` (both optional;
  the default is the first offered MCP tool with `{}`); `<name>` is the offered name or the server's own tool name if
  exactly one matches. It calls that tool once, then answers `MCP result: <result JSON>. Tools offered: <sorted names,
  comma-separated>.` (or `MCP error: ...` after a tool error).
- `test:history`: answers with what it was given, as one streamed chunk: `Turn {k}. You said: p1 | ... | pk. I
  answered {m} times before.` (every user prompt in the messages, then the number of model responses among them).
  Proves that a conversation turn receives the earlier turns.
- `test:approval`: calls the tool named in the prompt JSON `{"tool": <name>, "args": {...}}` (or the first offered
  tool with `{}`), after the agent's tool-approval policy let it through; then answers one line per tool return:
  `Tool <name> outcome=<outcome> content=<content>` (outcome `success`, `denied`, `failed`, ...).
- `test:hang`: a provider that never answers; the request ends only by its time bound or by a cancel.

More models are added here when a case needs one.

## Event types

`GET /runs/{id}/events` returns `[{seq, type, data, ts}]`; the SSE stream sends the same payload in frames named
`run_event`, with `id: <seq>`. A case asserts only the `type` and, in a story item, the `data.step_id`:

- `run_started`, `step_started:act`, `...` (any number of events), `run_completed`.

The list of types a case may name is [`event-types.yaml`](event-types.yaml): the literals of the Python build's
`RunEventType` (a test keeps the two in step), with a second list, `post_end`, of the types a build may write after
the run's terminal event (post-turn memory, scores, run subscriptions, agent messages; `ends_once` tolerates exactly
these). `text_delta` is sent only live and never stored.

The checks that run after a case (`invariants:`):

- `event_integrity`: `seq` is 0, 1, 2, ... without gap or repeat.
- `ends_once`: exactly one `run_completed` or `run_failed`; after it only `post_end` types.
- `sse_replay`: for several resume points (`after_seq` and `Last-Event-ID`), the stream's frames with an id are exactly
  the stored events after that point, in order, with `id == seq` and the same `type`. Frames without an id (status,
  deltas, heartbeats) are ignored.
- `tenant_isolation`: every agent, workflow, MCP server and run the case created answers 404 to another fresh tenant.

## The fake MCP server

The runner starts one fake MCP server (Streamable HTTP at `/mcp`, `127.0.0.1`, a free port) and registers it with the
API as an MCP server whose request headers include `X-Conformance-Case: <case run id>`. The build must send the
registered headers on every request to a server, so the suite can count calls per case. Tools:

| Tool | Behaviour |
| --- | --- |
| `lookup(order_id)` | Returns `{"order_id", "status": "shipped"}`. Annotated `readOnlyHint: true`. |
| `create_ticket(title)` | Returns `{"ticket_id"}`. Changes something (no annotation), so it is a side effect that must not be sent twice. |
| `slow(seconds)` | Sleeps up to 30 s, then returns `{"slept"}`. |

The build must be allowed to reach `127.0.0.1` (see `fake_server_allow_env`).
