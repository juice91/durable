# Continuous integration

The test workflows live in `.github/workflows/`:

| Workflow | Runs on | What it does |
| --- | --- | --- |
| `ci.yml` (**CI**) | pull requests, pushes to main, manual | Hosted runners: `python` (import contracts, DB-free unit tests, script tests), `studio` (lint, tsc), `studio-test` (five vitest shards), `studio-guards` (every pull request), `deploy-checks` (manifests, workflow lint, deploy tests), `site` (the website build and link check). A `changes` job decides which of them apply. |
| `ci-heavy.yml` (**CI Heavy**) | same-repository pull requests, pushes to main, nightly, manual | The self-hosted Mac Studio: Postgres-backed package suites, run-store suite, script tests and API suite. The nightly adds the worker suite and the recovery suite in jobs of their own ([The nightly](#the-nightly)). |
| `compose.yml` (**Compose quick start**) | pull requests that touch the quick start, pushes to main that touch what its images carry, nightly, manual | Builds the images, runs `docker compose up` from fresh volumes, creates the admin with the setup code, signs in, starts it again and removes it (`scripts/ci/compose_smoke.py`). Afterwards it removes its images and caps the build cache (`scripts/ci/compose_runner.sh`). Not part of the deploy gate. |
| `deploy.yml` | manual | The deploy gate needs CI and CI Heavy green on the commit (or on an identical tree). |

## What runs on a pull request

A pull request runs **the tests its change affects**; a push to `main` runs everything.

- **Python** (the `python` job in CI, the three suite steps in CI Heavy): `scripts/ci/affected.py`
  lists the changed files (`git diff` from the merge base with the base branch), maps each to a uv
  workspace member, and adds every member that depends on a changed one, transitively. The graph
  comes from each member's `pyproject.toml`: `[project].dependencies`, `[project.optional-dependencies]`,
  `[dependency-groups]`, and the `workspace = true` entries of `[tool.uv.sources]`. The output is the
  test directories of the affected members, with the reason for each (JSON, or a table with
  `--format table`). `scripts/ci/select-tests.sh` runs it per suite and writes the step summary.
- **System manifest** (the `python` job, always, pure Python): `scripts/ci/system_manifest.py --check` fails
  when `docs/platform/system-manifest.yaml` has drifted from the code: a stale generated block (limits, tools,
  step kinds, triggers, providers, gaps, context budgets), a pattern or gap that does not resolve in the
  capability registry, a hand-written string that repeats a generated number, a worker or MCP control tool with
  no registry entry, a Platform layer over budget, or hand-written changes without a higher `manifest_version`.
  After changing a source constant, run `uv run python scripts/ci/system_manifest.py --write`.
- **Settings registry** (the `python` job, always, pure Python): `scripts/ci/settings_registry.py --check` fails
  when the generated tables of `docs/configuration.md` or `docs/configuration-tuning.md` differ from
  `eap_schemas.settings`, when the code names an `EAP_*` variable that is neither declared there nor in
  `scripts/ci/settings-undeclared.txt`, or when that list is longer than it must be or than the base commit's (it
  may only shrink). After changing a declaration, run `uv run python scripts/ci/settings_registry.py --write`.
- **CI script tests** (the `python` job, always, DB-free): `tests/ci`, the tests of that check. They belong to no
  workspace member, so the selection never lists them; a change under `tests/ci/` starts the `python` job.
- **Script tests** (`tests/scripts`, the tests of `scripts/` and of one example script; they belong to no
  workspace member): `affected.py` selects them on a full run, on a change to a member they import (`eap_api`,
  `eap_knowledge`, `eap_schemas`) and on a change to `examples/copilotkit-agui/scripts/`; a change under `scripts/` or
  `tests/scripts/` is a full run anyway. CI's `python` job runs them without a database (the live `kb_import` check
  skips) and always runs the two `dev-*.sh` shell tests. CI Heavy runs them again with Postgres, and the pgvector
  upgrade shell test on throw-away Docker containers and volumes.
- **Studio** (`studio-test`): `vitest run --changed <merge-base>` (vitest's import-graph selection),
  still split into five shards so the check names do not change. A shard with nothing to run passes.
  `lint` and `tsc` run only when a Studio path changed (the `changes` filter), as before.
  On CI each shard runs vitest with `maxWorkers: 3` (override with `VITEST_MAX_WORKERS`): the default of
  cores-1 workers per shard put ~36 jsdom workers on the ten-core Mac when four shards overlapped, and the
  tests timed out. Test and hook timeouts are 15 s everywhere; `findBy`/`waitFor` use 8 s.
- **Studio guard tests** (`studio-guards`, every pull request, no path filter): the tests that read the source
  tree (hard-coded colours, accessibility timeouts, layout, route literals, the page list and the like) check files
  they do not import, so `--changed` misses them. `scripts/ci/studio-guards.sh` runs them: the quick files whole,
  and in the five files that also render pages only the scanning `describe`. A test that walks a directory
  (`readdirSync`) and is not listed there fails the job, as does a listed title that was renamed.
- **Jobs with nothing to run still succeed.** CI Heavy skips the Postgres container, the install and
  the migration when no suite is affected and reports "no affected Python tests" in the step summary.
  Job and check names are the same as before, so branch protection and the deploy gate keep working.
- **The step summary lists what ran and why**: the mode (affected or full), the reason, the paths per
  suite, and the changed files with the member each one affects.

### Selection rules

First match wins, per changed file:

| Change | Result |
| --- | --- |
| `examples/copilotkit-agui/scripts/` (not `*.md`) | The script tests. |
| `docs/`, `apps/docs/`, `site/`, `examples/`, `spikes/`, `.planning/`, any `*.md` | No tests. (CI Heavy does not start for these at all.) The `site` job builds the website for `docs/` and `site/` changes. |
| `apps/studio/`, `package.json`, `pnpm-*.yaml`, `.npmrc` | Studio tests only, no Python tests. |
| `tests/deploy/`, `deploy/`, `compose.yaml`, `.dockerignore`, other `.github/` files | The deploy checks (their own `deploy-checks` job), no member tests. |
| root `pyproject.toml`, `uv.lock`, `.github/workflows/ci*.yml`, `scripts/ci/`, any `conftest.py`, the rest of `tests/` | **Everything.** |
| `packages/db` | Everything: its pytest plugin (`eap_db.testing`) loads in every session. |
| the model modules `eap_db` imports (`eap_api/models.py`, `eap_api/{mcp_servers,workflows}/models.py`, `eap_worker/tickets.py`) | Everything, for the same reason. |
| a path no rule knows (`config/`, `infrastructure/`, `scripts/`, new top-level paths) | Everything, to be safe. |
| a file inside a workspace member | That member's tests plus the tests of every member that depends on it. |

Two kinds of edge the pyprojects cannot express are written down in `affected.py`
(`TEST_ONLY_DEPENDENCIES`): a few tests import a package their own package does not declare
(for example the pricing tests import `eap_api` and `eap_worker`). Such an edge is one step: a change
to `eap_api` reruns the pricing tests but not everything that depends on pricing.
`tests/deploy/test_ci_affected.py` fails if a package imports another workspace package without a
declared or listed edge, so the graph cannot drift silently.

CI Heavy only runs the suites it ran before (package suites, run-store, API); a worker-only change
selects the DB-free tests of the packages it touches and no worker suite, as the worker suite stays
nightly.

## The nightly

CI Heavy's nightly runs four jobs side by side, one per self-hosted runner, each with a `timeout-minutes` of 90:

| Job | What it runs |
| --- | --- |
| `heavy` | The package, run-store and API suites, as on `main`. |
| `nightly (worker, 1, 2)` and `nightly (worker, 2, 2)` | One half each of the worker suite. `scripts/ci/shard.py` deals the test files out in path order, so every file runs in exactly one shard. |
| `nightly (recovery, 1, 1)` | `tests/recovery`. |

- Every job has a Postgres of its own (container name unique per run, attempt, suite and shard; port chosen by
  Docker) and removes it with its data volume when it ends, also after a failure or a cancel. Nothing is shared
  between jobs. Within a shard the tests run serially: they share that shard's DBOS database.
- `nightly-record` remembers the commit as green, so an unchanged `main` is skipped the next night, only when
  all four succeeded.
- Both nightly suites print their 30 slowest tests (`--durations=30`). When a job nears the limit, first look
  there for waits that never end early (a fixture polling for a status that does not occur costs its whole
  timeout on every test), then add a shard to the matrix; heavy plus the matrix should stay within the number
  of runners, or jobs queue.
- By hand: **Run workflow** with `nightly` set to `true` (default `false`).

## Forcing a full run

- Add the **`ci:full`** label to the pull request, then re-run the workflow. The selection step reads
  the labels through the API on every run, so a re-run sees a label added after the first run.
  (If the labels cannot be read, the run is full.)
- Run the workflow manually (**Actions → CI** or **CI Heavy → Run workflow**) with `full` set to
  `true` (the default). With `full` set to `false` a manual run selects against `origin/main`
  like a pull request.

## Why main stays full

Selection is a pull request optimisation. The deploy gate needs CI and CI Heavy green on the main
commit, and a green run on main must mean the whole suite passed on that exact tree: a missed
dependency edge, a flaky interaction between merged pull requests, or a stale base would otherwise
reach a deploy unnoticed. Pushes to `main`, the nightly CI Heavy and every manual run (by default)
therefore run every suite. A pull request that selects too little is caught on main, and the guard
test above plus `ci:full` keep that rare.

The deploy gate counts only **full** runs. It accepts a green run for the exact commit (a push to
main), or a green run of a different commit with an identical tree if that run was a push to main or
a manual run with `full=true`. A manual run says so in its title (`run-name` in `ci.yml` and
`ci-heavy.yml`: "... (manual, full=true)"), which the gate reads from the runs API; a pull request
run is selective, so it is ignored even when green.

## Running the hosted CI on the Mac Studio

When GitHub-hosted runners are unavailable (a billing or spending-limit stop), `ci.yml` can run on the
self-hosted Mac Studio runners. Set a repository variable holding a JSON label array:

```sh
gh variable set CI_RUNNER --body '["self-hosted","self-hosted-runner"]'
```

Every job in `ci.yml` reads `runs-on: ${{ vars.CI_RUNNER && fromJSON(vars.CI_RUNNER) || 'ubuntu-latest' }}`,
so with the variable set they land on the Studio runners and without it on `ubuntu-latest`.

What changes while it is set:

- Pull request jobs run only for branches of this repository (the same guard as CI Heavy); a pull
  request from a fork gets no CI jobs rather than running its code on the Studio.
- The five Studio shards queue behind each other on the four runners instead of running in parallel,
  and the four share one Mac, so they also compete for CPU.
  Each job has a `timeout-minutes` so a stuck job cannot hold a runner.
- Nothing else differs: the token stays `contents: read`, and the job names the deploy gate reads are the same.

To go back to hosted runners, delete the variable: `gh variable delete CI_RUNNER`. The public export
has no such variable and always uses `ubuntu-latest`.

## Running the selection locally

```sh
python3 scripts/ci/affected.py --format table              # against origin/main
python3 scripts/ci/affected.py --base main --head HEAD     # JSON
python3 scripts/ci/affected.py --files-from - <<< 'packages/pricing/src/eap_pricing/x.py'
```

The tests for the script and the workflow shapes are `tests/deploy/test_ci_affected.py` and
`tests/deploy/test_workflows.py`; the shard script's are `tests/ci/test_shard.py`.
