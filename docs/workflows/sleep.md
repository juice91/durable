# Sleep steps

A `sleep` step waits for minutes to days, then the workflow goes on. Use it to publish at a chosen time, to follow up
tomorrow, or to give an outside system time before asking again. The wait is durable: it holds no worker thread, a
restart or a deploy does not lose it, and cancelling the run ends it.

## The step

A `sleep` step takes exactly one of `duration` and `until`, and a `next` like any other step. It is one step type with
two fields (as `loop` takes `while` or `until`) because both end at one moment: the engine turns either into a wake-up
time, and everything after that is the same.

| Field | Value |
|---|---|
| `duration` | A whole number of seconds, or an ISO 8601 duration: `"PT90M"`, `"P3D"`, `"P1DT12H"`, `"P2W"`. Hours, minutes and seconds follow a `T` (three days is `"P3D"`, not `"PT3D"`). Years, months and fractions are not accepted. |
| `until` | An ISO 8601 date and time with an offset: `"2026-12-01T09:00:00+08:00"` or `"…Z"`. A time without an offset is refused. A time in the past continues at once. |

Either field may be a literal, a `{"$ref": …}` or a `{"$template": …}`, resolved when the step starts, like any step
input. A sleep lasts at least 1 second and at most 30 days. Publishing checks a literal `duration` (its form and range)
and the form of a literal `until`; everything that depends on the run or the clock is checked when the step starts:

| `error_code` | Meaning |
|---|---|
| `input_ref_missing` | The `$ref` or placeholder did not resolve. |
| `sleep_invalid` | The value is not a duration, or not a timestamp with an offset. |
| `sleep_too_long` | The wake-up is more than 30 days ahead. |
| `workflow_deadline_exceeded` | The wake-up is after the run's own deadline. |

The step's output is `{"wake_at": …, "woke_at": …}` (ISO 8601, UTC): the time it aimed for and the time it ended.

## An example

[`scheduled-follow-up.json`](../../examples/workflows/scheduled-follow-up.json) waits until a time the run is given,
opens a ticket, waits three days and opens the follow-up:

<!-- example: scheduled-follow-up.json /spec/steps/0 -->
```json
{"id": "wait_start", "type": "sleep", "until": {"$ref": "input.start_at"}, "next": "open_ticket"}
```

<!-- example: scheduled-follow-up.json /spec/steps/2 -->
```json
{"id": "wait_review", "type": "sleep", "duration": "P3D", "next": "follow_up"}
```

Name a sleep step for what it waits for (`wait_review`, `cool_down`), following the
[step id convention](authoring.md).

## While a run sleeps

- The run's `status` stays `running`; its `display_status` is `sleeping` and `wake_at` is the earliest wake-up still
  ahead. `GET /api/v1/runs?status=sleeping` lists sleeping runs. A run that also waits for an approval shows
  `waiting_approval`, and one whose worker is gone shows `recovering`.
- The event log gets `step_sleeping` (`step:{id}:sleeping`, `{step_id, wake_at}`) between `step_started` and
  `step_completed`. Studio shows the wake-up time on the run page; AG-UI clients see the step's status `sleeping`.
- The MCP tool `workflow.run.wait` returns as soon as the run sleeps past the wait, with `wake_at`.
- Cancelling the run ends the wait within a few seconds; nothing after it runs.

## Restarts and deploys

The wake-up time is computed once, when the step starts, and stored. A new worker reads it and waits only for the rest;
a wake-up that passed while no worker was running continues as soon as one is back. A deploy does not wait for sleeping
runs.

## Where it can be used

At the top level, in a `parallel` branch, and in `foreach` and `loop` bodies (each iteration sleeps on its own; a
`foreach` with `concurrency` sleeps that many items at once). A [schedule](../guides/schedules.md) starts a new run at
its time whether or not an earlier run is still asleep.

A run has a [deadline](deadlines.md#the-runs-deadline). Unless the workflow sets `limits.max_run_duration`, it is
`EAP_WORKFLOW_MAX_RUN_SECONDS` (14 days) and a workflow with a sleep step gets 30 days more, once: the deadline covers
one longest sleep plus the usual run time, not any number of them. A loop that sleeps again and again stops with
`workflow_deadline_exceeded` when its next wake-up would pass that deadline.

An eval run waits for its cases, so a test suite for a workflow that sleeps takes at least as long as the sleep; give
such a workflow an input that shortens the wait.

## `sleep` step or `clock.sleep`

| | `sleep` step | `clock.sleep` tool |
|---|---|---|
| Length | 1 second to 30 days, or until a time | 1 to 120 seconds |
| Used by | a workflow step | a workflow tool step or an agent |
| A restart in the middle | waits for the rest | repeats the whole wait |
| Cancel | ends the wait | ends after the wait |
| Shown as | `sleeping`, with the wake-up time | a running tool call |

Use the `sleep` step for any wait that belongs to the workflow. Keep `clock.sleep` for a short pause inside a step:
pacing calls, or an agent that has to wait a few seconds.
