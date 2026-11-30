# Deadlines and timeouts

A step that waits for a person (`approval`, `input`) has a deadline, and the workflow says what happens when it passes.
A run has a deadline too. Both are fixed when the wait or the run starts and stored, so a restart, a deploy or a changed
setting never moves them.

## A step's deadline

A waiting step takes exactly one of these:

| Field | Value |
|---|---|
| `timeout` | A whole number of seconds, or an ISO 8601 duration (`"PT4H"`, `"P7D"`, `"P12W"`; no years or months), counted from the step's start. 1 second to 90 days. |
| `deadline` | An ISO 8601 date and time with an offset (`"2026-12-01T09:00:00+08:00"`), at most 90 days ahead. A time in the past times out at once. |
| `timeout_hours` | A whole number from 1 to 168. Older definitions use it; it behaves as before. |

`timeout` and `deadline` may also be a `{"$ref": …}` or a `{"$template": …}`, read when the step starts. Publishing
checks a literal; a value from the run's data is checked when the step starts:

| `error_code` | Meaning |
|---|---|
| `input_ref_missing` | The `$ref` or placeholder did not resolve. |
| `timeout_invalid` | The value is not a duration, or not a timestamp with an offset. |
| `timeout_too_long` | The deadline is more than 90 days ahead. |

## What happens at the deadline

`on_timeout` chooses; without it the run fails.

| `on_timeout` | Steps | At the deadline |
|---|---|---|
| `fail` (default) | approval, input | The run fails with `approval_timeout`. |
| `continue` | approval, input | The run goes to `timeout_next` (required, a step of the same graph). The step's output is `{"timed_out": true}`. |
| `approve` | approval | The step is approved by `system:timeout`: `{"approved": true, "decided_by": "system:timeout", "timed_out": true}`. |
| `reject` | approval | The step is rejected by `system:timeout`, and the run fails with `approval_rejected`. |
| `default` | input | `default_data` is submitted by `system:timeout`: `{"data": …, "decided_by": "system:timeout", "timed_out": true}`. It must satisfy `resume_schema`; publishing checks it. |

A person's decision and the timeout write the same record, and the first one stands. A person who answers after the
platform decided gets `409` with who decided and when. Every action but `fail` is written to the audit log
(`approval.timeout`, actor `system:timeout`).

`timeout_next` is an edge of the graph like `next`: publishing checks that it exists, that the graph stays free of cycles,
and that a step reads only outputs that exist on every path to it. After `continue`, the waiting step's output has no
`approved` or `data` field, so a step reached on both paths should test it with a `branch`
(`{"op": "exists", "left": {"$ref": "steps.review.output.timed_out"}}`).

A wait whose `on_timeout` is `continue`, `approve` or `default` lets the run go on when nobody decides. It does not
count as a person approving the workflow's side effects, so a [webhook trigger](../webhooks.md) or an export of such a
workflow keeps its warning.

## A sub-workflow's deadline

A [`workflow` step](sub-workflows.md) may take a `timeout` or a `deadline` (not both, no `timeout_hours`), with the same
forms and limits. It is recorded when the step starts (event `step_deadline`). When it passes before the child has ended,
the child run is cancelled with everything below it (its `cancel_requested` says `system:timeout`), and then:

| `on_timeout` | The step |
|---|---|
| `fail` (default) | fails with `child_run_timeout`, whatever `on_error` says. |
| `continue` | goes to `timeout_next` with the output `{"timed_out": true}`. |

A child that ends before the cancel lands wins: its result is the step's. A child with a side effect of unknown outcome
ends the parent `needs_attention`. `remind_before` is not offered here: nobody is asked anything.

## Reminders

`remind_before` (a duration, for example `"P1D"`) records a reminder that long before the deadline: the event
`step_reminder`, a "Reminded" badge in the **Approvals** inbox and the same note on the run page. It is written once,
and only while nobody has decided. When the whole wait is shorter than `remind_before`, the reminder comes at once. No
message is sent outside the platform.

## An example

[`approval-escalation.json`](../../examples/workflows/approval-escalation.json) fills in a default category after two
days, asks for an approval for a week, and escalates to a second approval that rejects by itself after two more weeks.

<!-- example: approval-escalation.json /spec/steps/1 -->
```json
{
  "id": "review", "type": "approval", "prompt": "Open this ticket?", "timeout": "P7D", "remind_before": "P1D",
  "on_timeout": "continue", "timeout_next": "escalate", "next": "open_ticket"
}
```

<!-- example: approval-escalation.json /spec/limits -->
```json
{"max_run_duration": "P45D"}
```

## The run's deadline

`limits.max_run_duration` (seconds or ISO 8601, 1 second to 365 days) is how long one run may live, counted from its
start.

Without it, the run gets `EAP_WORKFLOW_MAX_RUN_SECONDS` (14 days) **plus the longest single wait the workflow can
make**, counted once: 30 days for a workflow with a [sleep step](sleep.md); for an approval or input step its `timeout`
or `timeout_hours`; for a `workflow` step its `timeout`; 90 days when the deadline is only known at run time
(`deadline`, or a `timeout` read from the run's data). The waits of the sub-workflows a run reaches count too. It is not the sum of the waits: a workflow that makes several long waits in a row sets `max_run_duration`.

The rule for every wait is the same: **nothing outlives the run's deadline.**

- No step starts after it (`workflow_deadline_exceeded`).
- A `sleep` that would wake after it fails at once, without waiting.
- A `workflow` step never waits past the run's deadline: the child is cancelled and the step fails
  `workflow_deadline_exceeded`.
- An approval or input step whose own deadline is later waits only until the run's. If nobody decides by then, the step
  fails `workflow_deadline_exceeded`. Its `on_timeout` does not apply: that is for the step's own deadline. The inbox and
  the run page say that the run deadline is the one that counts.
- A step-by-step pause keeps its own timeout.

The run's deadline is recorded when it starts (`run_started` carries it), so changing the setting or publishing a new
version does not move it. Runs started before this rule existed keep waiting as they did.

## Where it can be used

`approval` and `input` steps run at the top level and in `parallel` branches, not in `foreach` or `loop` bodies;
`sleep` and `workflow` steps run there too. The run deadline applies everywhere. Cancelling the run ends every wait and
removes it from the inbox.
