# Conformance suite

A black-box proof of what Durable does. Cases are YAML files; the runner is a pytest plugin that talks to a running
build only over HTTP, SSE, the MCP protocol of its own fake server and a few process controls. Nothing under this
directory imports an `eap_*` package (an import-linter contract and `tests/test_contract_drift.py` check it), and the
suite reads no database.

- [CONTRACT.md](CONTRACT.md): what a build must provide (target file, crash contract, scripted models, event types).
- `cases/<area>/<name>.yaml`: one scenario per file, tagged with the requirement ids it checks.
- `targets/`: how to reach and control a build. `python-dev.yaml` is today's Python build on a throwaway stack.

## Run it

```sh
uv sync --all-packages --frozen
bash conformance/run.sh
```

`run.sh` needs Docker and `uv`. It starts Postgres (a throwaway container on a free port), migrates it, starts the API
and one worker, and runs three passes: the cases that crash nothing, four at a time; then the crash and restart cases,
one at a time, with the plugin owning the worker; then the MCP crash case again with `python-dev-all.yaml`
(`restartable: all`). It removes everything on exit, also after Ctrl-C or SIGTERM. The exit code is non-zero when a
pass failed. Logs go to `.dev/conformance/`.

```sh
bash conformance/run.sh -- -k fr-5          # extra pytest arguments for passes 1 and 2
CONF_KEEP=1 bash conformance/run.sh         # keep the database container (the names are printed)
CONF_TARGET=path/to/target.yaml bash conformance/run.sh --external   # a stack somebody else runs
```

With `--external` nothing is started: the target names a running API, and crash and restart cases run only when the
target allows restarting (`restartable: worker` or `all`); with `none` they are reported as skipped, never as passed.

Run one case against a stack that is already up (`CONF_*` as `run.sh` exports them):

```sh
uv run pytest -p no:eap_db conformance/cases -m "not crash" --target conformance/targets/python-dev.yaml -k fr-2
```

The runner's own tests need no stack: `uv run pytest -p no:eap_db conformance/tests -q`.

## Write a case

A case is one YAML file under `cases/<area>/`. Copy the closest existing one. A mistake (a misspelled step or field,
an event type that is not listed, a requirement without its `asserts` sentence) fails at collection with the file, the
step index and the field.

```yaml
id: nfr-2-mcp-step-crash-after-call
title: one sentence, what the case shows
requirements: [NFR-2]                    # ids from the system specification
asserts:                                 # per id: the specification sentence this case checks
  NFR-2: "..."
setup: [...]                             # creates what the steps need
steps: [...]                             # what happens, in order
expect: {...}                            # what must be true at the end
invariants: [event_integrity, ends_once, sse_replay, tenant_isolation]
known_failure: "issue 12"                # optional: see below
```

Every case runs in its own tenant. `{name}` and `{name.field}` in any string refer to what a step stored with `as:` or
a setup step stored under its `name:` (for example `{echo.id}`, `{run.id}`); `{fake_url}` and `{tenant}` exist too.

### Setup steps

| Step | Fields |
| --- | --- |
| `agent` | `name` (the reference), `spec` (the agent spec), `publish: true` |
| `workflow` | `name`, `spec` (the workflow definition), `publish: true` |
| `mcp_server` | `name`: registers the suite's fake MCP server under that name, with the case's header |

### Steps

| Step | Fields |
| --- | --- |
| `request` | `method`, `path` (relative to `base_url`), `json`, `headers`, `expect_status`, `expect_json` (subset match), `expect_headers` (subset, names case-insensitive), `as` |
| `start_run` | `agent` or `workflow` (a reference), `input` (a string for an agent, a mapping for a workflow), `version`, `as`, `expect_status` |
| `turn` | `agent`, `conversation` (a name; the conversation is created at the first turn), `input`, `as` |
| `approve`, `reject` | `run`, `step` |
| `resume` | `run`, `step`, `input` (sent as the step's `data`) |
| `cancel` | `run` |
| `arm_crash` | `point`, `event_key`: restarts the worker so that it exits 137 at `point` (see CONTRACT.md); put it **before** `start_run` |
| `await_crash` | `within` (seconds, default 120): the worker must exit with 137, then a clean worker starts |
| `restart_worker` | restarts the worker |
| `wait` | `run`, and `status: [..]` and/or `event: <story item>`, `within` (seconds, default 120). A wait polls; when it runs out of time it reports the run's last status and its last 10 event types |

A case with `arm_crash`, `await_crash` or `restart_worker` is a **crash case**: it carries the pytest marker `crash`
and runs alone in the second pass. Before it starts, no run of any tenant of the suite may be queued or running.

### Expectations

| Block | Fields |
| --- | --- |
| `run` | `run`, `status`, `fields` (subset match on `GET /runs/{id}`) |
| `events` | `run`, `story`: a list of `type`, `type:step_id` or `...` (any number of events, zero included). Without `...` the story must account for every event |
| `sse` | `run`, `after_seq`, `story` over the frames that carry an id |
| `fake_calls` | a count per tool, `{create_ticket: 1}`: every tool of the fake server must match, an unnamed tool means zero |

`run`, `events` and `sse` take a list of mappings as well as one mapping.

### Event types

Stories use event **types** (`run_started`, `step_started:act`), never internal event keys. The allowed types are in
[`event-types.yaml`](event-types.yaml). A type that is not listed fails at collection.

### Where YAML is not enough

YAML is the default. A requirement the vocabulary cannot say (a signed webhook body, a multipart upload, two
requests at the same moment) may be written as a plain pytest file under `cases/` that uses only HTTP and imports no
`eap_*` module (`tests/test_contract_drift.py` fails on one that does). The orchestrator's review checks that YAML
really could not say it.

### Known failures

A case that fails on today's build is either wrong (fix it in the same change) or a bug in the build: keep the case
and add `known_failure: "<issue>"`. It runs as a strict expected failure: it does not fail the run while the bug
exists, and it **fails the run once it passes**, so the line is removed when the bug is fixed.

### Rules

- A wait never sleeps a fixed time: it polls for a condition with a deadline.
- Assert what the specification says, not Python's accidental behaviour (exact error wording, field order, timing).
- Scripted models only (`test:*`); nothing leaves `127.0.0.1`.
- Do not read a database. If a requirement cannot be seen from outside, list it as internal rather than adding a
  back door.
