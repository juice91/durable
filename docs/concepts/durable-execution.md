# Durable execution

A run is executed as a sequence of recorded steps. When a worker process dies, because of a crash, a deploy or a machine
restart, the run is picked up again and continues from the record: by a worker with the same executor id when it starts,
or by another live worker of the same version once the first one has stayed away too long.

## What recovery does

| Where the process died | What recovery does |
| --- | --- |
| After a step was recorded | The step is **not** run again. Its recorded result is used. |
| While a model was answering | The model request is made again. The half-streamed text of the first attempt is dropped by the interface. |
| While a read-only tool or an `http.request` GET was running | The call is made again. |
| After a tool that changes something may have reached the outside world, and before its result was recorded | See below: the platform does not blindly repeat a call whose outcome it cannot know. |
| In the API, after the run was recorded and before it was handed to the queue | The run stays `queued` with no workflow. Its client's retry, or the worker's sweep after about a minute, starts it as recorded. See below. |
| While a run waited for a person | The run is still waiting. The wait is a row in Postgres, not a process in memory. |

## Starting a run: recorded first, then handed over

The API records a run in Postgres in one commit and then hands it to the queue. The run record is in the application
database and the queue is in the DBOS system database, so one transaction cannot cover both. If the API process dies between them, the run is `queued` and has no workflow. What the
platform guarantees:

- **The run is started, not closed.** The worker's stranded-runs sweep finds a recorded run that is still `queued`, has
  no workflow, and has not changed for `EAP_STRANDED_RUNS_HANDOFF_GRACE_SECONDS` (60 s), and launches it with exactly what
  the row records (the same agent or workflow version, input and options), as a client's retry would. Each launch is
  written to the audit log (`run.handoff_relaunch`).
- **One workflow.** The workflow id is the run id, so a client's retry and two sweep ticks that overlap attach to the one
  workflow; they do not start a second run.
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

Before a tool call that changes something, the worker **reserves** a key for it in the database. It then makes the call and
**completes** the reservation with the result.

- A recovered step that finds a completed reservation uses the recorded result.
- A recovered step that finds a reservation without a result cannot know whether the call arrived. For `http.request`
  and `http.request_unsafe` (every method but GET) and for MCP tools that may write, the run ends in the status
  `needs_attention` and the call is **not** sent again. A person checks the other system and decides. A workflow
  `mcp_tool` step whose published tool is read-only has no reservation and is called again. The same status follows,
  without any crash, when such a call was sent and [its answer was lost](#timeouts-and-dropped-connections).
- A run that fails for another reason (for example a database outage that outlasts the retries, a cancel or a lost
  worker) while a reservation of its own has no result also ends `needs_attention`, not `failed`; the error is kept and
  the end event names the reservation (`unknown_side_effect`). Repeating such a run is a person's decision, as for any
  run.
- Reservations of the runs below it count in two cases. A cancel stops the whole tree and counts all of them. The sweep
  for a lost worker ends one run at a time and counts only those of runs below it that have already ended, because a run
  that is still alive may still finish its write. A run that fails by itself does not look at the runs below it and stays
  `failed` (a child it waited for is [another case](#child-runs-with-an-unknown-outcome)).
- A tool whose external service deduplicates by an idempotency key may be called again with the same key, and the
  service answers with the first result.

## Timeouts and dropped connections

A lost answer while the worker keeps running is treated like a crash for calls that change something: the other side
may have done the work, so the run does not send the call again.

- **MCP tools that may write.** A timeout or a dropped connection after the request may have been sent ends the run
  `needs_attention`.
- **`http.request` and `http.request_unsafe`, every method but `GET`.** The same: the run ends `needs_attention`, and
  `on_error: continue` does not keep it. With `max_redirects`, once a hop that was not a `GET` has been sent, any later
  failure of the call counts too, also when the outbound policy refuses to connect to a later hop.
- **Nothing was sent** (the outbound policy, name resolution, a refused connection, a connect timeout, a TLS failure):
  an ordinary error result.
- **An answer arrived**, whatever its status: a result. A 502 or 504 from a proxy is such a result, and it does not prove
  that the service behind the proxy did nothing. Check before you send the request again.
- **A `GET`** that fails is an ordinary error result (`http_timeout`, `http_connect_failed`).

The same rule covers the platform's own tools that start a run (`workflows__run_now`, and the Architect's workflow run
and evaluation run starts): when the answer is lost, the calling run ends `needs_attention`. When the call was certainly
not sent, it is an ordinary error result. Their other writes set a state again or are refused when repeated, and a lost
answer of one of those is an error result that says the call may or may not have run.

Running a workflow again is a new call. Exactly-once delivery needs the other side's help; for a call that must not
happen twice, use an idempotency key that the other service honours and check the other system before you repeat it.

## Child runs with an unknown outcome

A run that waits for a child run does not hand an unknown outcome to its model as an error to act on.

- **An agent or workflow called as a tool, or a workflow step that starts a child.** When the child ends
  `needs_attention`, or is stopped (its `timeout_seconds`, a cancel, a lost worker) while a reservation in its tree has
  no result, the calling run ends `needs_attention` too, through every level. The error names the tool and the child run
  id; open that run to see the cause. `on_error: continue` does not keep it. A child that ended without such a
  reservation is an ordinary tool error, as before.
- **Other tool calls of the same model response** run one after another. The calls before the unknown one ran once;
  the calls after it are not run, as after a direct call with an unknown outcome.
- **A background child or a run subscription** cannot end a run that may be over. Its message says that the outcome is
  unknown, that a person must check, and that the work must not be started again
  ([done and escalation](../agents/communication.md#done-and-escalation)). This is an instruction to the model, not a
  block: nothing refuses a later call that starts the same work.

A run that has ended (`completed`, `failed` or `skipped`) and has a run below it that ended `needs_attention` names
that run: `child_attention_run_id` in `GET /runs/{run_id}`, `GET /runs` and the MCP tool `workflow.run.get`, and the
notice "A child run needs attention" on the run page in Studio. It is read from the child when the run is shown, so it
also appears for a child that ends later. While the child is still running there is no notice yet: check the child runs
before you start the work again.

What stays possible: a person, or a later turn of a conversation that a person asks to try again, can start the work
again. A turn that ended `needs_attention` does not stop the next turn.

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
