# Approvals

A run can stop and wait for a person. The wait is stored in Postgres, so it survives restarts and deploys, and it can
last days. Approve, reject and timeout compete for one decision: exactly one of them wins.

## In a workflow

An `approval` step shows a prompt and continues only when someone approves. An `input` step asks for data that must match
a JSON Schema; the submitted object becomes the step's output.

```json
{ "id": "review", "type": "approval", "prompt": "Publish this note?", "timeout_hours": 72, "next": "publish" }
```

A step waits until its `timeout` (up to 90 days), its absolute `deadline` or its `timeout_hours` (1 to 168). By default
a rejected or expired approval ends the run as failed; `on_timeout` can instead continue at another step, approve,
reject or submit default data, and `remind_before` flags the wait in the inbox before it ends. See
[Deadlines and timeouts](../workflows/deadlines.md).

## On an agent's tools

List the tools that need a decision in the agent's `approvals`:

```json
"approvals": { "tools": ["http.request"], "timeout_hours": 24 }
```

MCP tools are written as `server/tool`. The default timeout is 24 hours. The run waits before the call; if the call is
denied, the model is told, with the approver's comment when there is one.

Some actions always need a person, for example publishing something the Architect drafted.

## Deciding

- **Studio:** the **Approvals** inbox lists what is waiting, and the run page shows the same card.
- **API:** `GET /api/v1/approvals` (`run_id` keeps one run's approvals and those of the runs under it), then
  `POST /api/v1/workflows/runs/{run_id}/steps/{step_id}/approve` or `/reject` for a workflow step, and
  `POST /api/v1/runs/{run_id}/tool-approvals/{tool_call_id}/approve` or `/deny` for a tool call.
- **MCP:** a client of the [control endpoint](../mcp-control.md) can list and decide approvals with a key that allows
  changes.

## Questions from child runs

A run an agent started in the background can ask a question ([talking to child runs](../agents/communication.md)). When
its parent cannot answer, the question is a card named `ask_parent`: approve it with your answer as the comment, or deny
it. The card says who asks, with what task, which agent started it and why a person is asked. The same approval rule
applies.
