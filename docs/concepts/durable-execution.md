# Durable execution

A run is executed as a sequence of recorded steps. When a worker process dies, because of a crash, a deploy or a machine
restart, a worker with the same executor id picks the run up again and continues from the record.

## What recovery does

| Where the process died | What recovery does |
| --- | --- |
| After a step was recorded | The step is **not** run again. Its recorded result is used. |
| While a model was answering | The model request is made again. The half-streamed text of the first attempt is dropped by the interface. |
| While a read-only tool was running | The tool is called again. |
| After a tool that changes something may have reached the outside world, and before its result was recorded | See below: the platform does not blindly repeat a call whose outcome it cannot know. |
| In the API, after the run was recorded and before it was handed to the queue | The run stays `queued` with no workflow. Its client's retry, or the worker's sweep after about a minute, starts it as recorded. See below. |
| While a run waited for a person | The run is still waiting. The wait is a row in Postgres, not a process in memory. |

## Starting a run: recorded first, then handed over

The API records a run in Postgres in one commit and then hands it to the queue; the queue lives in the system database,
so the two are separate writes. If the API process dies between them, the run is `queued` and has no workflow. What the
platform guarantees:

- **The run is started, not closed.** The worker's stranded-runs sweep finds a recorded run that is still `queued`, has
  no workflow, and has not changed for `EAP_STRANDED_RUNS_HANDOFF_GRACE_SECONDS` (60 s), and launches it with exactly what
  the row records (the same agent or workflow version, input and options), as a client's retry would. Each launch is
  written to the audit log (`run.handoff_relaunch`).
- **Never twice.** The workflow id is the run id, so a client's retry and two sweep ticks that overlap attach to the one
  workflow; the run executes once.
- **Not a promise of immediacy.** Without a retry, the run starts after the grace plus up to one sweep interval (30 s by
  default). A client that needs it sooner repeats its request with the same run id.
- **Limits.** A run the client cancelled is never launched. Child runs are started by their parent. A knowledge-base
  source sync is started by its request's retry (the sweep does not launch it). If DBOS refuses the launch
  `EAP_STRANDED_RUNS_HANDOFF_ATTEMPTS` times (3), or the run cannot be launched (its agent or workflow version is gone), or
  the worker was down for longer than `EAP_STRANDED_RUNS_MISSING_GRACE_SECONDS` (15 minutes), the sweep finishes the run
  as `failed` (`run_stranded`), as it does for any run whose workflow is gone.
- **A refused hand-off is different.** When the API itself cannot enqueue, it answers 503 and marks the run failed; the
  same request with the same run id starts it again.

## Calls with side effects: reserve, call, complete

Before a call that changes something, the worker **reserves** a key for it in the database. It then makes the call and
**completes** the reservation with the result.

- A recovered step that finds a completed reservation uses the recorded result.
- A recovered step that finds a reservation without a result cannot know whether the call arrived. For `http.request` and
  for calls to MCP tools, the run ends in the status `needs_attention` and the call is **not** sent again. A person checks
  the other system and decides.
- A run that fails for another reason (for example a database outage that outlasts the retries) while one of its own
  reservations has no result also ends `needs_attention`, not `failed`; the error is kept and the end event names the
  reservation (`unknown_side_effect`). A child run is judged by its own reservations. Repeating such a run is a person's
  decision, as for any run.
- A tool whose external service deduplicates by an idempotency key may be called again with the same key, and the
  service answers with the first result.

This is the honest limit of any system that talks to services it does not control: exactly-once delivery needs the other
side's help. Where that help is missing, Durable stops and says so.

## Determinism

A recovered run must take the same path as the first attempt. Anything that could differ on a second look (the clock,
the "latest" version of an agent, a deadline) is read once inside a step and recorded.

## See it yourself

Start a workflow with a few slow steps, restart the worker while it runs, and open the run in Studio: the header shows a
**Recovered** badge, and the completed steps were not run again. The walkthrough is in
[Proving durability](../workflows/proving-durability.md).

With the Docker Compose quick start, restart the worker with:

```sh
docker compose restart worker
```

The repository's crash-injection suite kills real API and worker processes at named points and checks these rules; see
[the suite's description](../../tests/recovery/README.md).
