# MCP servers: idle stop, Test and keep-running

A managed MCP server (one the platform runs for you, installed from the catalog) is a pod in the cluster. To save
resources the worker's runtime sweep (every minute) stops a managed server that nobody has used for
`EAP_MCP_IDLE_MINUTES` minutes (default 30, 1 to 10080). Its objects stay; only the pod is scaled down. The server
list shows the state as a pill: **Running**, **Stopped (idle)**, **Starting** or **Failed**.

`EAP_MCP_RUNTIME_SWEEP_SCHEDULE=off` turns idle stop off. Set both variables for the API as well as the worker: a
managed server's `idle_stop_minutes` in the API (`null` with idle stop off) is what Studio's server form states.

## Using a server's tools

An agent is offered the tools its definition names in `mcp_tools`, and a model decides when to call them. A workflow
calls one tool with fixed arguments in an [`mcp_tool` step](workflows/authoring.md#mcp-tool-steps). Both need the
server's [grant](iam.md#agent-and-workflow-grants).

## Secrets in headers

A header value may be `secret:<name>` or contain one (`Bearer secret:<name>`); the connection test, a direct tool run
and agent runs open it the same way. See [How a tool call is guarded](tools/guarded-tool-calls.md#mcp-server-headers).

## The Architect can add servers

The built-in Architect installs catalog entries, connects remote servers by `https` URL and enables, disables, starts,
stops or restarts servers, each only after a person approves the card. Headers and secret variables are
`secret:<name>` references. See [The Architect](architect.md#mcp-servers).

## A Bot can propose a server

A Bot with the `operations.propose` tool can propose `mcp_server.connect` or `mcp_server.install` as a card (tier 3). It names
the URL or the catalog entry and the header names or variables; the person it acts for picks a stored secret for each header,
types the value of each secret variable into a masked field, and types the server's name to confirm. No credential passes
through the Bot. See [Operations as cards](agents/operations.md).

## Test starts a stopped server

The **Test connection** button (`POST /mcp-servers/{id}/test`) starts a stopped managed server and waits for it, up to
`EAP_MCP_TEST_START_TIMEOUT_SECONDS` (default 60, at most 300), then runs the test. The answer carries
`runtime: {state, started, waited_ms, idle_minutes}` (`state` is the state before the test). Studio says:

- Started in time: "Started the server (idle for 30 min) and tested it: OK".
- Not ready in time (`error_code: "runtime_starting"`): "Server is starting, test again in a moment", with a Retry button.
- A runtime in `failed` (`runtime_not_running`, with `runtime.last_error`) and every other code: "Connection failed".

A `runtime_starting` answer is not stored as the server's last test result. An agent run also starts a stopped server
on demand; the first call after an idle stop is slower by the pod's start time.

## Keep running

Edit a managed server and tick **Keep running (never stop when idle)** (`PATCH /mcp-servers/{id}` with
`{"keep_warm": true}`, managed servers only; stored as `mcp_servers.keep_warm`). The sweep skips its runtime however
long it has been idle. The cost is a pod that runs all the time.

## Tool hints and badges

The test's tool list carries each tool's MCP annotation hints when the server sends annotations: `readOnlyHint`,
`destructiveHint`, `openWorldHint` and `idempotentHint`, booleans only, and only the ones the server stated. The agent
editor's Tools step (after **Load tools**) reads them:

| The server states | Studio shows |
|---|---|
| `readOnlyHint: true`, and not `destructiveHint: true` | **read-only** |
| `readOnlyHint: false`, `destructiveHint: true` or `openWorldHint: true` | **sends data out** (beside **read-only** for a read-only tool of an open world, such as a web search) |
| none of these, or no annotations | no badge: unknown |

A tool with annotations that do not say it is read-only, or that say it is destructive, also carries a suggestion to
require approval. Hints are the server's own claims: they never change what an agent may call or what needs approval.
In a workflow's [`mcp_tool` step](workflows/authoring.md#mcp-tool-steps), `readOnlyHint: true` decides one thing: the
call is not recorded on the side-effect ledger, so a recovered run may repeat it.
