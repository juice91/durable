# Tools

Agents and workflow steps call tools by id. `GET /api/v1/tools` lists the tools of your installation with their input and
output schemas; `EAP_ALLOWED_TOOLS` limits which may be used. Tools from other systems come in through
[MCP servers](../mcp-servers.md).

## Built-in tools

| Tool | What it does |
| --- | --- |
| [`http.request`](http-request.md) | Calls an HTTP API under the outbound policy, with stored secrets by reference. |
| [`feed.parse`](feed-parse.md) | Reads an RSS or Atom document. |
| [`html.extract`](html-extract.md) | Extracts text and fields from HTML. |
| [`json.query`](json-query.md) | Selects and shapes JSON. |
| [`text.check`](text-check.md) | Checks text against length and content rules. |
| [`workflow.history`](workflow-history.md) | Reads results of the workflow's own earlier runs. |
| [`clock.now`](clock.md) | The current time. |
| [`ui.suggest_replies`](suggest-replies.md) | Shows the person short replies as buttons under an agent's answer in Studio's chat. |
| `clock.sleep` | Waits 1 to 120 seconds, for pacing and demonstrations. For a longer wait use a workflow [`sleep` step](../workflows/sleep.md). |
| `workflow.return` | Ends a workflow run with a result. |
| `secrets.request` | Asks a person for a secret on an approval card with a masked input. |
| `tickets.create` | A demonstration ticket tool used by the examples and tests. |

A tool that changes something outside the platform reserves its call before making it
([Durable execution](../concepts/durable-execution.md)).

## Integrations: Bluesky

Tools that serve one outside service. Studio lists them apart from the built-in tools, under the service's name.

| Tool | What it does |
| --- | --- |
| [`atproto.richtext`](atproto-richtext.md) | Format Bluesky post: hashtags and links. It formats text only; it does not post. |
