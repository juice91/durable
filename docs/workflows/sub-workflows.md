# Sub-workflows

A `workflow` step runs another published workflow as a **child run** and waits for its result. The child's output is
the step's output. Use it to keep one definition of a piece of work (collect the news, post with a link card, run the
checks) and call it from several workflows, instead of copying its steps.

```json
{
  "id": "collect",
  "type": "workflow",
  "workflow_id": "7f0c2a1e-3b5d-4a8e-9c11-2d6f0e4b9a57",
  "version": null,
  "input": { "topic": { "$ref": "input.topic" } },
  "on_error": "fail",
  "next": "pick"
}
```

| Field | Meaning |
| --- | --- |
| `workflow_id` | A workflow of the same tenant. |
| `version` | A published version to pin. `null` (the default): the latest version published **when the top run started**. |
| `input` | The child's input object, written like a tool step's input (`$ref` and `$template` work at any depth). |
| `on_error` | `fail` (default) or `continue`. |
| `timeout` / `deadline` | Optional, at most one: how long the step waits for the child ([Deadlines and timeouts](deadlines.md#a-sub-workflows-deadline)). |
| `on_timeout`, `timeout_next` | `fail` (default) or `continue` to `timeout_next`. |
| `next` | As for any step. |

A later step reads the child's output as `{"$ref": "steps.collect.output"}`, or a field of it as
`steps.collect.output.<field>`. The child's output is what its own run returns: the output of the step that ended its
path (a `workflow.return` value), checked against the child's `output_schema`. It counts against the parent's step
output cap (32 KiB by default) like any other step.

A `workflow` step works at the top level, in a branch arm, in a `parallel` branch and in a `foreach` or `loop` body.
A `foreach` over items starts one child run per item, under the step's `concurrency`.

## Which version runs

An unpinned step does not mean "whatever is latest when the step is reached". When the top run starts, the worker
resolves every unpinned step it can reach, including those of the children's children, records the answer on the run
(`run_started.sub_workflows`) and gives the same answer to every run below it. A version published while the run is
going changes nothing for that run, and a recovered run takes the same path. Pin `version` when a workflow must keep
calling one version.

## What publishing checks

Publishing (and restoring) a workflow with a `workflow` step refuses (422, naming the step):

- a workflow that does not exist in the tenant, is archived, or has no published version (a draft cannot be run);
- a pinned `version` that does not exist;
- a cycle: a workflow that runs itself, directly or through others (`workflow_cycle: A -> C -> B -> A`);
- nesting deeper than the limit (`workflow_depth_exceeded`);
- literal input that does not fit the child's `input_schema` (a value built with `$ref` or `$template` is checked at
  run time).

Starting a run re-checks that the children can still be run. Archiving a workflow does not look for parents that call
it: their runs are refused, or fail at the step with `workflow_archived`.

## At run time

- The parent waits durably. The child is its own DBOS workflow and its own run (kind `workflow`, `parent_run_id` and
  `parent_step_id` set); the parent holds no queue slot while it waits.
- The child run's id is derived from the parent run, the step and the loop iteration, so a crash at any point resumes
  the same child. A second child is never started.
- The input is validated against the child version's `input_schema` before the child is created.
- A child may [sleep](sleep.md) or wait for a person. A run without `limits.max_run_duration` gets the longest single
  wait of any workflow it reaches on top of its [run deadline](deadlines.md#the-runs-deadline), and so do the runs
  below it.
- The child keeps its own events, its own pause, approval and input steps, its own `limits` and its own run deadline.
  The parent never waits past its own run deadline, nor past the step's `timeout`: the child is cancelled then.
  The parent's `limits.max_cost_usd` counts the child's cost, and is checked before the step starts; it does not
  stop a child that is already running.
- Cancelling the parent cancels its running children, at every level. A child run can also be cancelled on its own.
- An approval or input step inside a child appears in the Approvals inbox (under the child workflow, with the top run
  as its root). The parent's run page says that the sub-workflow is waiting and links to it.
- An AG-UI client or an external run client following the parent does not receive the child's interrupts; it sees
  the parent step running until the child's approval or input is answered in Studio or through the child run.
- A child run cancelled on its own while it waits for a person is noticed by the parent within about a second.
- `workflow.history` in a child workflow sees its runs whether they were started directly or by a parent.

## Failure, cancel and skip

| The child run ends | The step |
| --- | --- |
| `completed` | completes with the child's output. |
| `skipped` (`workflow.return` with `outcome: "skipped"`) | completes with the child's output; `step_completed` has `child_status: "skipped"`. The parent run is **not** marked skipped. Branch on the returned value to end the parent early. |
| `failed` | fails with `child_run_failed`; the child's code is in `child_error_code`. |
| cancelled | fails with `child_run_cancelled`, or as `needs_attention` when a change outside the platform had no recorded result. |
| `needs_attention` (a side effect of unknown outcome) | fails and the parent ends `needs_attention`, whatever `on_error` says. |

With `on_error: "continue"` a failed or cancelled child does not fail the parent: the step's output is
`{"error": {"code": "child_run_failed", "message": "...", "child_run_id": "...", "child_error_code": "..."}}`, and a
branch can test `exists steps.<id>.output.error`.

A step that cannot start a child at all fails the run, whatever `on_error` says: `workflow_not_found`,
`workflow_not_published`, `workflow_archived`, `workflow_depth_exceeded`, `child_input_invalid` (the message names the
input paths and the schema keywords, never the values). The same holds for `derived_run_mismatch` (also for an agent
step): the step's child run id already names a run that is not this step's child.

## Who may do what

- **Publishing** a workflow that calls another needs `run` on every workflow it calls: from a role, or from a runner
  grant on that workflow.
- **At run time** the child acts for whoever the parent acts for, and gets its own agent-bound grants **intersected
  with the parent's**. Publishing the parent lists what the children use (secrets, MCP servers) on the publish card,
  and an admin's approval grants it to the parent. A child's agent steps use their agents' grants, as everywhere.

Details: [Sub-workflows in the IAM guide](../iam.md#sub-workflows). An agent can call a workflow the same way, as a
tool ([workflows as tools](../agents/workflow-tools.md)); those child runs share the depth limit below.

## Limits

| Variable | Default | Meaning |
| --- | --- | --- |
| `EAP_WORKFLOW_MAX_DEPTH` | 5 | Levels of sub-workflows below a top run (1 to 10). Checked by the API at publish and run start, and recorded by the worker when the top run starts. |
