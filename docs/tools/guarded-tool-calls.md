# How a tool call is guarded

Every tool call goes through one path, whoever makes it: an agent's built-in tool, an MCP tool, a workflow `tool` or
[`mcp_tool`](../workflows/authoring.md#mcp-tool-steps) step and a tool test run (`eap_worker.guarded_call`). In order:

1. **Names.** The `secret:<name>` references in the arguments, in the positions the tool's declaration resolves.
2. **Grants.** Under [agent-bound grants](../iam.md#agent-and-workflow-grants) every name must be in the run's set,
   checked before any value is read.
3. **Provenance and resolution.** A reference is replaced by the stored value only where its author wrote it (below).
4. **Ledger.** A call with a side effect is reserved on the side-effect ledger. A recovered step uses the recorded result.
   Without one, it does not send the call again, unless the tool is declared idempotent. Nor does
   the run send an HTTP or MCP write again after a
   [lost answer](../concepts/durable-execution.md#timeouts-and-dropped-connections).
5. **The call.**
6. **Redaction** from the result and from any error of the resolved values and of every secret used earlier in the
   run, or in a workflow and the runs it starts, because a stateful server can show what an earlier call typed. Images
   (screenshots) cannot be masked. The old value of a secret rotated or deleted during a run is no longer masked, and
   neither is a value another run typed into a shared server.

A refusal is the same for every tool and caller: the result `{"error": {"code", "message"}}` with
`permission_denied`, `secret_not_found` or `secret_unreadable`, and nothing is called. In a workflow it fails the
step with that code; an agent's model sees it as the tool's answer.

## Where a reference resolves

| Caller | Resolves |
|---|---|
| Workflow `tool` or `mcp_tool` step | only a reference the published definition writes, at that place in the step's `input` |
| Tool test run | the references in the input the person typed |
| Agent run | the references in the model's arguments, after a person approves the call |

**Run data is text.** A `secret:<name>` string that reaches a workflow step through `$ref` or a `$template`
placeholder (the run input, a webhook delivery, a step's output, a loop item, a parent workflow's input) is passed
to the tool **as written**. It is not replaced and not refused, so data that merely mentions a reference does not
fail a run. In a `$template`, a reference in the template's own text resolves where one may sit inside a longer
string (an `http.request` header): `"Bearer secret:api {{input.suffix}}"`. A name a placeholder builds or extends
(`secret:{{input.name}}`, `secret:api{{input.n}}`) never resolves. To use a secret, write its reference in the step.

**A reference the model chose waits for approval.** In an agent run, a built-in or MCP tool call whose arguments hold
a reference the tool would resolve waits for a person, whatever the spec's `approvals` says; an evaluation run and a
loop body deny it, as they deny every approval. A tool's declaration may allow named arguments
(`SecretArguments.without_approval`); no built-in tool does. A tool that stores definitions (the Architect's), returns
its input (`workflow.return`) or only names a secret (`secrets.request`) resolves none.

## The side-effect ledger

A tool declared `side_effect` (for an `mcp_tool` step: any tool the server does not declare read-only) is recorded
before it is called. If the worker stops after the call and before the
result is saved, the recovered run does not call it again: it ends `needs_attention`. A declaration changes this:

| Declaration | Effect |
|---|---|
| `external_idempotent` | an agent run may repeat the call (a workflow step and a tool run never do) |
| `repeatable_when` | argument values that make a call safe to repeat: `http.request` with `method: GET` |
| `own_ledger` | the tool reserves its own key in an agent run (`tickets.create`, `kb.source.sync`, the Architect's publishing tools) |

An agent run's key is the run id, the model request number and the tool call id, so a call id a provider reuses in a
later response is a different call. A run that was already under way when this rule was deployed keeps its earlier
behaviour (the `guarded-tool-calls` patch).

## MCP server headers

A server's header value may be a reference (`secret:<name>`) or contain one (`Bearer secret:<name>`). The worker,
the connection test and a direct tool run open headers the same way. They come with the server grant at run time; in
the connection test and a direct run, under grant enforcement, the caller must be allowed to grant each referenced
secret (`permission_denied`). An unknown name is `secret_not_found`. A managed server's environment values are
different: there a reference must be the whole value.
