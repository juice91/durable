# Workflows as tools

An agent can list **published workflows** of its tenant in `workflow_tools`. The model then sees one tool per entry,
with the workflow's input schema as the tool's parameters, and can run that process during a conversation.

```json
{
  "name": "Support lead",
  "model": {"provider": "litellm", "name": "qwen3.8"},
  "instructions": "Answer questions. When the customer asks for a refund, start the refund workflow.",
  "workflow_tools": [
    {"workflow_id": "6f0c5e5e-6d0a-4e0e-9d1e-0123456789ab", "name": "refund", "timeout_seconds": 3600},
    {"workflow_id": "7a1d6f6f-7e1b-4f1f-8e2f-1234567890bc", "version": 4, "mode": "background"}
  ]
}
```

| Field | Default | Meaning |
|---|---|---|
| `workflow_id` | required | A published, non-archived workflow of the same tenant. One entry per workflow, at most 8. |
| `name` | derived | The tool name the model sees: `^[a-z][a-z0-9_]{0,40}$`. Default: the workflow's name in lower case with runs of other characters turned into `_` (`Refund Request` → `refund_request`). It may not equal another tool's name. |
| `description` | derived | What the model is told the tool is for. Default: the workflow's name and description. |
| `version` | `latest` | `latest` is resolved **once per call**, inside a recorded step; an integer pins that version. |
| `mode` | `wait` | `wait` returns the workflow's output; `background` returns a run reference as soon as the workflow has started, and the end is [reported to the caller](communication.md#done-and-escalation) later. |
| `timeout_seconds` | 300 | 1 to 86400. How long a `wait` call waits, approvals and inputs included; then the child is cancelled. Ignored by `background`. |
| `max_calls_per_run` | 5 | 1 to 20 calls of this tool in one run. |

Defaults are left out of the stored spec, so a spec that never used the field keeps its exact JSON and `spec_hash`.

## What the model sees

`<name>(<the workflow's input schema>)`. A workflow's input schema is always an object schema, as a tool's arguments are. Arguments that do not match the schema are a tool error
the model can correct (paths and JSON Schema keywords only, never the values).

| Mode | Result |
|---|---|
| `wait` | `{"run_id": ..., "status": "completed" \| "skipped", "output": ...}`; the output is the workflow's, bounded at 32 KiB (longer output is cut with a `[output truncated: N bytes omitted]` marker). |
| `background` | `{"run_id": ..., "status": "started"}` at once. |

Only the arguments cross into the child: none of the caller's request context, conversation, attachments or model
override.

A call that cannot give an answer is a **tool error**, not a run failure. The exception is a child whose outcome is
unknown: it ended `needs_attention`, or it was stopped while a change outside the platform had no recorded result. Then
the calling run ends `needs_attention` too, with `side_effect_outcome_unknown` naming the tool and the child run
([child runs](../concepts/durable-execution.md#child-runs-with-an-unknown-outcome)).

| Code | When |
|---|---|
| `workflow_tool_input_invalid` | the arguments do not match the workflow's input schema |
| `workflow_tool_max_calls` | the run already made `max_calls_per_run` calls of this tool |
| `workflow_tool_depth_exceeded` | the call would nest deeper than `EAP_WORKFLOW_MAX_DEPTH` (default 5) |
| `workflow_tool_timeout` | the workflow did not finish in `timeout_seconds`; it was cancelled |
| `workflow_tool_failed` | the workflow run failed (its own error code is in the message) |
| `workflow_tool_cancelled` | the workflow run was cancelled |
| `workflow_tool_needs_person` | the caller never waits for a person (an evaluation case, an agent step in a loop body) and the workflow has an approval or input step |
| `workflow_tool_unknown_workflow`, `workflow_tool_workflow_archived`, `workflow_tool_not_published`, `workflow_tool_version_not_found` | the workflow changed after publish |

## Waiting, approvals and long workflows

**Decision:** a call waits by default, because the model usually needs the answer. Approval and input steps inside the
workflow appear in the approvals inbox as for any workflow run (an approver of the **workflow** decides them); the agent
run shows `waiting_approval`, and the chat and the run view show "Waiting on workflow X" with a link to the child run.
The wait counts against `timeout_seconds`, so raise it (up to a day) for a workflow that waits for a person. When the
timeout passes, the child and its open approvals are cancelled.

An evaluation case and an agent step inside a loop body never wait for a person: a workflow with an approval or input
step (its sub-workflows included) is refused there, and approvals of agent steps inside a called workflow are denied at
once. An evaluation runs the called workflows for real (the run options list a side-effect warning).

For a workflow that runs longer than a conversation turn should, set `mode: "background"`. The call returns the run
reference at once; the workflow keeps running after the agent run has ended and its approvals appear in the inbox. When
it ends, the agent is told how ([done and escalation](communication.md#done-and-escalation)): a new turn of the
conversation, or, for a run without one that is still running, a message at its next step. Cancelling the agent run's
tree while it is still running cancels the child too.

## How it runs, and why it is durable

A call starts a **child run** with the same machinery a [`workflow` step](../workflows/sub-workflows.md) uses: a `runs`
row with `parent_run_id` = the agent run and `parent_step_id` = the tool call id, and a child DBOS workflow
`eap.workflow_run` whose workflow id is the child run id, `uuid5("{run_id}:workflow_tool:{tool_call_id}")`.

- A worker kill never starts a second child: the id is deterministic and DBOS records the start. Both workflows resume,
  and the child's side effects keep their own
  [guards](../concepts/durable-execution.md#calls-with-side-effects-reserve-call-complete).
- The agent run awaits the child's DBOS workflow: no queue slot and no polling.
- `latest` is resolved once, in the step that creates the child row; a replay reads the recorded version.
- A run found under the child id that is not this call's child (another workflow, parent, version or input) is not used:
  the call answers the tool error `derived_run_mismatch`.
- Sub-workflow steps inside the child pin their unpinned versions when the child starts.

## Authorization

- **Publishing** an agent (also a restore, a publish approval, and a draft test run) needs permission to **`run`** each
  referenced workflow: the tenant's editor or admin role, or a runner grant on the workflow. Otherwise 403 (404 when
  the caller may not even read it). A later published run does not ask again: publishing is the authorization.
- The child run acts for the same person as the agent run, in the same tenant. Another tenant's workflow is unknown.
- With [agent-bound grants](../iam.md#agent-and-workflow-grants) enforced, the child may use only what **both** the
  workflow and the calling agent run were granted. Publishing the agent therefore lists what its workflow tools use
  (secrets and MCP servers, through their sub-workflow steps too) on the publish card, and an admin's approval grants it
  to the agent; the workflow needs its own grants as always. An agent step inside the workflow is its own agent run and
  uses that agent's grants, as in any workflow.

## Nesting

A child run's depth is the number of runs above it, shared with sub-workflow steps and bounded by
`EAP_WORKFLOW_MAX_DEPTH` (default 5). Publish does not look for a loop through a workflow's agent steps back to the same
workflow; the depth cap stops it at run time.

## Observability

The agent run's event log gets `workflow_tool_started` (`child_run_id`, workflow, version, depth, mode) and
`workflow_tool_completed` (status `completed | skipped | started | failed | cancelled | timeout | refused`, error code,
`truncated`), keys `workflow_tool:{call}:started|completed`, without input or output values. In the trace the child
run nests under the tool call (`tool_call` span, `workflow_tool: true`).

## Studio and the Architect

Agent editor → **Tools** step → **Workflows as tools**, next to Agents as tools. The Architect's agent format has a
`workflow_tools` field limited to its allow-list: published workflows of the tenant whose input is an object (on the
Architect page, only those the person may run). Publishing what it drafts needs the same `run` permission.

## Not (yet) covered

- AG-UI clients see a workflow call as an ordinary tool call; the two `workflow_tool_*` events are silent there, and
  the child's interrupts are answered in Studio.
