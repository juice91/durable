# Demo: see it work, with no model key

The demo starts Durable on your machine and runs real workflows on it. It needs no model provider key and no account
anywhere. **The model's answers are scripted:** the demo uses the platform's test models, so no model is called. Every
other part is the product as it ships: the API, the worker, Postgres and Studio.

It shows four things and checks each one:

1. **The flow.** A workflow reads some data, an agent reviews it, a person approves, and the result is sent to an
   outside service.
2. **Interrupted.** The worker is killed in the middle of the run. After it starts again the run continues from its last
   completed step. Completed steps do not run again, and the service receives the result exactly once.
3. **Reused.** Two workflows use the same reviewer agent and pin its version. After a new version of the agent is
   published, both still run the version they pin.
4. **A lost answer.** The service takes a request and drops the connection. The run stops as `needs_attention`, and the
   request is not sent again.

## Run it

You need Docker with Compose 2.24.4 or later, Python 3.9 or later, about 8 GB of memory for the first build and 5 GB of
disk.

```sh
git clone https://github.com/juice91/durable.git
cd durable
python3 scripts/demo/demo.py
```

The first run builds the two images, which takes several minutes. Later runs take about a minute. The script exits with
a non-zero status when one of the statements is false. You can run it again: each run publishes new agents and
workflows.

## What you see

Ids, the batch name and times differ from run to run.

```text
Durable demo. The model's answers are scripted (test models): no model is called and no key is needed.
Starting the Compose project 'durable-demo'. The first run builds the images, which takes minutes.

Publishing the reviewer agent and three workflows (batch ef528a).

== 1 and 2. A run with an approval, and a killed worker ==
  run 3ec5be1f-2d98-405a-8584-509c6a579b7b: http://localhost:3100/workflows/18c96a06-042c-43f5-b9a1-0d6019314b76/runs/3ec5be1f-2d98-405a-8584-509c6a579b7b
  completed steps: read_orders, review, review_gate
  the step read_budget is running: the outside service is holding its answer
  killing the worker now: docker compose kill worker
  observed  worker container: exited 137 (killed). The run is running, read_budget is not finished
  starting the worker again
  the run is waiting for approval; the script approves it as the demo admin, through the API
  observed  run 3ec5be1f-2d98-405a-8584-509c6a579b7b is completed
  observed  steps completed: read_orders, review, review_gate, read_budget, approve, send, send_gate, ret_sent
  observed  approval: approved by localadmin:demo-admin
  observed  the service received 1 result, with the reviewer's (scripted) answer in it
  observed  after the restart the run is completed; it was resumed 1 time(s)
  observed  review was not run again: still one agent run, finished at 2026-12-13T16:09:46.633371+00:00, before the kill
  observed  read_orders was not run again: the service counted 1 request
  observed  read_budget, the step that was interrupted, ran again: 2 requests (it only reads)
  observed  requests that sent the result: 1

== 3. The same reviewer in two workflows ==
  published version 2 of the reviewer; both workflows pin version 1
  observed  the agent run by itself uses version 2: Instructions: Approve every order. (rules changed after the workflows were published)
  observed  workflow "review only", run debd52ec-9099-403b-a8ce-ac74116a6f8f: completed, reviewer version 1: Instructions: Approve orders that stay within the budget. (first version of these rules)
  observed  workflow "review and approval (stopped after the review)", run 7d645283-801b-49f9-97e4-31ea2e8184f2: completed, reviewer version 1: Instructions: Approve orders that stay within the budget. (first version of these rules)

== 4. A lost answer ==
  run dbeb921f-12c1-4e63-bd2f-69c09577f689: http://localhost:3100/workflows/e2616bcd-22a5-48f0-bee1-dfc29d58050b/runs/dbeb921f-12c1-4e63-bd2f-69c09577f689
  observed  the service took the request and closed the connection; the run is needs_attention
  the run says: SideEffectOutcomeUnknown: a tool's external side effect may or may not have happened; check the external system
  observed  requests the service counted: 1
  killing and starting the worker once more, to see that nothing is sent again
  observed  after the restart the run is needs_attention and the count is 1

Statements
  1. TRUE   A workflow read data, an agent reviewed it, a person approved, and the service received the result.
  2. TRUE   The worker was killed mid-run. The run continued from its last completed step, completed steps did not run again, and the service received the result exactly once.
  3. TRUE   Two workflows use the same reviewer. A new version of it was published, and both still ran the version they pin.
  4. TRUE   The service took a request and dropped the connection. The run stopped as needs_attention and the request was not sent again.

The stack is still running. To look at the runs: python3 scripts/demo/demo.py --set-password, then open http://localhost:3100
To remove it: python3 scripts/demo/demo.py --remove
```

## Look at the runs in Studio

The stack keeps running after the demo. Choose a password, then sign in as `demo-admin`:

```sh
python3 scripts/demo/demo.py --set-password
```

Open `http://localhost:3100`. The run addresses printed by the demo lead to each run and its steps.

## Approve by hand

```sh
python3 scripts/demo/demo.py --manual-approval
```

The script asks you to choose a password, and waits at the approval. Sign in at `http://localhost:3100/approvals` as
`demo-admin` and approve **Send the reviewed orders?**. The script then goes on.

## How it is set up

The demo is `compose.yaml` plus [`compose.demo.yaml`](../compose.demo.yaml), as a stack of its own: Compose project
`durable-demo`, its own volumes, its own image tag and Studio on port 3100. An installation you started with the
[quick start](quickstart-compose.md) is not changed and can keep running. The script refuses a project that has volumes
it did not make.

The override changes three settings, for this stack only:

| Setting | Value | Why |
| --- | --- | --- |
| `EAP_ALLOWED_MODELS` | `test:*` | only the scripted test models |
| `EAP_ALLOWED_TOOLS` | `http.request_unsafe,workflow.return` | the two tools the workflows use |
| `EAP_HTTP_UNSAFE_ALLOW_HOSTS` | `demo-service:8080` | the outside service |

The "outside service" is a small program ([`scripts/demo/service.py`](../scripts/demo/service.py)) in a container of its
own. It is published nowhere: only the other containers can reach it. It counts every request, which is how the demo
knows what was sent. Its address is private, and `http.request` refuses private addresses, so the workflows use
[`http.request_unsafe`](tools/http-request-unsafe.md) with that one host listed. Do not add these settings to an
installation you care about.

The admin account is created for the demo with a random password that is not printed or stored. Each run sets a new one.

To interrupt the worker, the service keeps one `GET` waiting. While the step that sent it is running, the script runs
`docker compose kill worker`, then starts the worker again. That step runs a second time, because it did not finish. It
only reads.

## What it does not show

- A real model. The reviewer's answer is its own instructions, which is how the demo can tell which version ran.
- A failure of Postgres. Runs are kept in Postgres; if it is lost, they are lost. See
  [Durable execution](concepts/durable-execution.md).
- A service that changes something twice when asked twice and whose answer is lost. The demo shows that Durable stops
  and does not send again; a person then checks the other side.

## Remove it

```sh
python3 scripts/demo/demo.py --remove
```

This removes the demo's containers, volumes, network and images. It removes nothing else: it refuses a project that is
not a demo.

If you started the demo with `--project` or `--port`, give the same options to later commands. If port 3100 is taken,
use `--port`.
