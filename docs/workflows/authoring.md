# Authoring workflows

Conventions for writing a workflow definition. The Architect follows them and the publish check
reports deviations.

## Reuse another workflow

A `workflow` step runs a published workflow as a child run, so a piece of work has one definition. Its id is a noun or
verb like any other step (`collect`, `post_card`). Pin `version` when the parent must not follow new versions. See
[Sub-workflows](sub-workflows.md) for version pinning, failure mapping and permissions. When the child's outcome is
unknown (a change outside the platform may or may not have been made), the parent ends `needs_attention`, whatever
`on_error` says; do not write a retry path for it.

## Publishing with draft agents

A workflow goes live only when every agent its steps run has a published version. The publish can publish the missing
ones with it: Studio's publish dialog and the Architect's workflow form list them with **Publish these agents too**
ticked, the API takes `{"publish_agents": true}` on `POST /api/v1/workflows/{id}/versions`
(`GET /api/v1/workflows/{id}/publish-check` lists them first), the Architect's `publish_workflow` takes
`publish_agents`, and so does an agent's [`workflows__publish`](../agents/supervision.md#publishing-the-workflows-draft-agents),
behind an approval card that names the agents. Each agent is published as its own publish would be (the same checks, `publish` right and audit
row, `created_via` naming the workflow), in one transaction: if one fails, nothing is published. An agent that already
has a published version is never published this way; a newer draft of it stays a draft. Without the option the publish
is refused and the refusal's `agents` names the drafts.

## MCP tool steps

An `mcp_tool` step calls one tool of a registered [MCP server](../mcp-servers.md) with fixed arguments. No model decides
whether or how to call it. Use a `tool` step for a platform tool, and an agent step when a model should choose.

```json
{"id": "create_issue", "type": "mcp_tool", "server": "tracker", "tool": "create_issue",
 "input": {"title": {"$ref": "input.title"}}, "on_error": "fail", "next": "report"}
```

| Field | Meaning |
|---|---|
| `server` | the name or the id of an MCP server of the tenant; a draft may leave it out and then cannot be published |
| `tool` | the tool's name on that server |
| `input` | the tool's arguments, with `$ref` and `$template` as in a `tool` step |
| `on_error`, `next` | as in a `tool` step; the step may sit in loop and `foreach` bodies and in parallel branches |
| `pin` | written by publish, never by you: the server's id, a hash of the tool's schema and whether the tool is read-only |

The step's output is the tool's structured content when the server sends it, else its text as one string.

**Publishing** lists the server's tools at that moment and refuses when the server is missing, disabled or cannot be
listed, when it has no such tool, or when a literal argument does not fit the tool's input schema. A value that comes
from `$ref` or `$template` is checked when the step runs. Restoring a version lists again. When a server changes a
tool, publish the unchanged draft again: that makes a new version built for the new schema. In Studio, the workflow
page offers **Publish again** for a workflow with an `mcp_tool` step and no unpublished changes.

**Permissions.** The workflow needs the server's [grant](../iam.md#agent-and-workflow-grants): a publish that newly
uses a server names it on the publish card, and an admin approves it. A `secret:<name>` written in `input` needs that
secret's grant. The grant is checked again before every call.

**Approval.** The step runs as published, without asking each time. Publish warns (`mcp_side_effect_tool`) for a tool
the server does not declare read-only (`readOnlyHint: true`). Put an `approval` step before it when a person should
decide each time.

**Calling once.** A call of a tool that is not read-only is recorded on the
[side-effect ledger](../tools/guarded-tool-calls.md#the-side-effect-ledger) before it is sent. If the worker stops, or
the connection fails, after the request may have reached the server, the run ends `needs_attention` and does not call
again. A read-only tool is not recorded: a recovered run calls it again, and a failed call is `mcp_call_failed`.

| Error code | Means |
|---|---|
| `mcp_server_not_found`, `mcp_server_disabled` | the server was removed or switched off |
| `permission_denied`, `secret_not_found`, `secret_unreadable` | a missing grant or secret; nothing was sent |
| `mcp_server_unavailable` | the server could not be reached or listed |
| `mcp_tool_not_found` | the server no longer has the tool |
| `mcp_tool_changed` | the tool's schema or read-only hint differs from what the version was published for; publish again |
| `mcp_tool_not_pinned` | the version records no tool schema; publish again |
| `tool_input_invalid` | an argument known only at run time does not fit the tool's schema |
| `mcp_call_rejected` | the server refused the request |
| `mcp_tool_error` | the tool answered with an error; the server's own text is not kept |
| `mcp_call_failed` | a read-only call failed |

`on_error: "continue"` keeps any of these as the step's output, `{"error": {"code", "message"}}`. It never keeps
`needs_attention`.

## Secrets in a step

Write a secret reference (`secret:<name>`) in the step's `input` itself. A reference that arrives through `$ref` or a
`$template` placeholder (run input, a step's output, a loop item) is passed on as text and never replaced by the
secret. See [How a tool call is guarded](../tools/guarded-tool-calls.md#where-a-reference-resolves).

## Calling a service

For an HTTP API that needs a key, give `http.request` a [connection](../connections.md) and a `path` instead of a URL
and a secret:

```json
{"id": "contacts", "type": "tool", "tool_id": "http.request",
 "input": {"method": "GET", "connection": "crm", "path": "/v1/contacts"}}
```

`connection` is a literal name; `path` may be a `$template`. Publishing refuses a step that gives neither `url` nor
`connection`, or `path` without a connection, and warns about a connection that does not exist
(`connection_not_found`) or cannot be used in a step (`connection_mode_unsupported`). No approval card appears for the
call: when a person must agree first, add an `approval` step before it.

## Changing an AT Protocol record

`com.atproto.repo.putRecord` replaces the whole record. To change one that exists (a profile, for example), read it
with `com.atproto.repo.getRecord`, keep every field of its `value`, change only what was asked (`json.query`'s
`merge()` does that) and send `swapRecord` with the `cid` just read; a new post is `createRecord`. Publishing warns
(`atproto_put_without_read`) about an `http.request` step that calls `putRecord` with no earlier `getRecord` or no
`swapRecord` in its body.

## Step naming

Step ids follow one convention, so workflows read the same everywhere:

| Step | Id | Examples |
|---|---|---|
| `branch` | `<subject>_gate` | `check_gate`, `login_gate`, `richtext_gate` |
| `workflow.return` tool step | `ret_<reason>` | `ret_posted`, `ret_dry`, `ret_check_failed` |
| every other step | a snake_case noun or verb that says what the step does | `fetch_rss`, `pick`, `write`, `check`, `post_thumb` |

No step id is longer than 40 characters. The rules apply at every depth: loop and `foreach` bodies
included, and the branches of a `parallel` step.

Publishing a workflow checks the ids. Each id that breaks the convention produces one
`step_id_convention` warning with the suggested name, for example `gate_check` on a branch suggests
`check_gate` and `r_posted` on a return suggests `ret_posted`. It is only a warning: the version is
published, and the warning appears wherever publish warnings do (the publish response's `warnings`,
the Architect's publish card and Studio). To adopt a suggestion, rename the step and update the
`next`, `default`, `start` and `$ref` paths that name it, then publish again.

## Waiting

A wait of minutes to days, or until a time, is a [`sleep` step](sleep.md): it survives restarts, holds no worker and
ends when the run is cancelled. The `clock.sleep` tool (1 to 120 seconds) is only for a short pause inside a step, such
as pacing calls. A wait for a person is an `approval` or `input` step; its deadline, what happens when it passes and
the run's own deadline are in [Deadlines and timeouts](deadlines.md).
