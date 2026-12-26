# Continuous integration

The test workflows live in `.github/workflows/`:

| Workflow | Runs on | What it does |
| --- | --- | --- |
| `ci.yml` (**CI**) | pull requests, pushes to main, manual | Hosted runners: `python` (import contracts, DB-free unit tests, script tests), `studio` (lint, tsc), `studio-test` (five vitest shards), `studio-guards` (every pull request), `deploy-checks` (manifests, workflow lint, deploy tests), `site` (the website build and link check). A `changes` job decides which of them apply. |
| `compose.yml` (**Compose quick start**) | pull requests that touch the quick start, pushes to main that touch what its images carry, nightly, manual | Builds the images, runs `docker compose up` from fresh volumes, creates the admin with the setup code, signs in, starts it again and removes it (`scripts/ci/compose_smoke.py`). Afterwards it removes its images and caps the build cache (`scripts/ci/compose_runner.sh`). |
| `conformance.yml` (**Conformance**) | pull requests and pushes to main (a pull request runs the suite only when it touches `conformance/`, the API, the worker, the packages, the plug-ins, `pyproject.toml`, `uv.lock` or the workflow itself; main always), manual | The black-box conformance suite ([conformance/README.md](../conformance/README.md)): `conformance/run.sh` brings up a throwaway Postgres container, the API and one worker, runs the YAML cases over HTTP, SSE and a fake MCP server (the crash cases alone, in a second pass), and removes everything. It needs Docker and takes about a minute once the dependencies are installed. Not a required check; the deploy gate does not wait for it. The runner's own tests (`conformance/tests`) need no Docker and run in the `python` job. |

This repository has these as well:

| Workflow | Runs on | What it does |
| --- | --- | --- |
| `security.yml` (**Security**) | pull requests, pushes to main, weekly, manual | Secret scan (gitleaks), dependency scan of the lockfiles (osv-scanner), Semgrep, and Trivy on the Dockerfiles, manifests and images. |
| `codeql.yml` (**CodeQL**) | pull requests, pushes to main, weekly | CodeQL for Python and JavaScript/TypeScript. |
| `pages.yml` (**Pages**) | pushes to main that change what the website is built from, manual | Builds and publishes the website. |
| `crash-tests.yml` (**Crash tests**) | pull requests and pushes to main that change the Python code, the migrations or the crash tests, nightly, manual | Hosted runners, in four parts, each with its own Postgres: `tests/recovery`, which kills real API and worker processes and checks what fresh ones do with the run. The model is scripted and the ticket service a fake; a failure of Postgres itself is not covered. |

`cla.yml`, `labeler.yml` and `release-public.yml` handle the contributor agreement, release-note labels and
releases; they run no tests.

**Known advisories.** The dependency scan fails on a HIGH or CRITICAL advisory that has a fixed version. An advisory
that cannot be fixed yet, for example a package that only a test tool pulls in, may be listed in `osv-scanner.toml` at
the repository root with an `id`, a `reason` and an expiry (`effectiveUntil`). osv-scanner leaves a listed advisory
out of its report until that date, then reports it again. Remove the entry when the dependency is upgraded.

**Pull requests from a fork run these checks too**, on GitHub-hosted runners, with a read-only token and no secret.
`labeler.yml` skips them, so a maintainer sets the release-note label. GitHub may hold the runs of a first-time
contributor until a maintainer approves them.

## What runs on a pull request

A pull request runs **the tests its change affects**; a push to `main` runs everything.

"Everything" means every suite `ci.yml` has. It has no suite that needs a database; the crash tests have a workflow of
their own. See [What this repository's CI does not run](#what-this-repositorys-ci-does-not-run).

- **Python** (the `python` job): `scripts/ci/affected.py`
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
  skips) and always runs the two `dev-*.sh` shell tests.
- **Studio** (`studio-test`): `vitest run --changed <merge-base>` (vitest's import-graph selection),
  still split into five shards so the check names do not change. A shard with nothing to run passes.
  `lint` and `tsc` run only when a Studio path changed (the `changes` filter), as before.
  On CI each shard runs vitest with `maxWorkers: 3` (override with `VITEST_MAX_WORKERS`).
  Test and hook timeouts are 15 s everywhere; `findBy`/`waitFor` use 8 s.
- **Python tests that read Studio** (the `python` job): some Python tests read files under `apps/studio/` as
  text (Studio's route table, its Next config, the public export scans), so a Studio-only change can break them.
  `STUDIO_GUARD_TESTS` in `affected.py` lists them; any change under `apps/studio/` runs them without a database.
  A new Python test that reads Studio goes in that list. One that needs Postgres cannot run there: the test that
  compares `src/test/fixtures/apiErrors.json` with the API's error messages still runs only when the API changes.
- **Studio guard tests** (`studio-guards`, every pull request, no path filter): the tests that read the source
  tree (hard-coded colours, accessibility timeouts, layout, route literals, the page list and the like) check files
  they do not import, so `--changed` misses them. `scripts/ci/studio-guards.sh` runs them: the quick files whole,
  and in the five files that also render pages only the scanning `describe`. A test that walks a directory
  (`readdirSync`) and is not listed there fails the job, as does a listed title that was renamed.
- **A skipped job is normal.** With no affected suite, the `python` job reports "No affected Python tests" and
  still runs its other checks.
- **The step summary lists what ran and why**: the mode (affected or full), the reason, the paths per
  suite, and the changed files with the member each one affects.

### Selection rules

First match wins, per changed file:

| Change | Result |
| --- | --- |
| `examples/copilotkit-agui/scripts/` (not `*.md`) | The script tests. |
| `docs/`, `apps/docs/`, `site/`, `examples/`, `spikes/`, `.planning/`, any `*.md` | No tests. The `site` job builds the website for `docs/` and `site/` changes. |
| `apps/studio/`, `package.json`, `pnpm-*.yaml`, `.npmrc` | Studio tests. A file under `apps/studio/` also selects the Python tests that read Studio as text (below); no other Python tests. |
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

## What this repository's CI does not run

The only test suite run against a database here is the crash tests (`crash-tests.yml`; the Compose quick start also
starts the real stack with Postgres, but only signs in). The `python` job runs the database-free suites listed in its
`unit` variable in `ci.yml`, plus a few checks of its own. These run only in the maintainer's own CI:

- the API, worker and run-store suites, and the package and plug-in suites that need Postgres;
- the two upgrade tests in `tests/recovery` (`test_ac_compat.py`, `test_lp17_upgrade_recovery.py`): they start an
  older build whose commit is not in this repository's history, so they are skipped here;
- the tests against real OpenFGA and ZITADEL servers.

A green check on a pull request therefore says nothing about them. If your change touches what they cover, run
them locally. They need Docker for the dev database, and they skip, with a reason, when it is not reachable: a
skipped suite is not a pass.

```sh
uv sync --all-packages --frozen
bash scripts/dev-db.sh up
uv run pytest -q apps/api              # or apps/worker (long), packages/run-store, any package or plug-in
uv run pytest -q tests/recovery        # the crash tests
bash scripts/dev-db.sh down
```

The real-server tests are opt-in and start throw-away containers: set `EAP_TEST_OPENFGA_DOCKER=1`
([IAM](iam.md)) or `EAP_TEST_ZITADEL_DOCKER=1` (`plugins/iam-zitadel/README.md`).

## Forcing a full run

- Add the **`ci:full`** label to the pull request, then re-run the workflow. The selection step reads
  the labels through the API on every run, so a re-run sees a label added after the first run.
  (If the labels cannot be read, the run is full.)
- Run the workflow manually (**Actions → CI → Run workflow**) with `full` set to
  `true` (the default). With `full` set to `false` a manual run selects against `origin/main`
  like a pull request.

## Why main stays full

Selection is a pull request optimisation. A push to `main` and a manual run (by default) run every suite of
`ci.yml`, so a missed dependency edge, a flaky interaction between merged pull requests or a stale base shows up
there. A pull request that selects too little is caught on `main`, and the guard test above plus `ci:full` keep
that rare.

## Running CI on your own runners

Every job in `ci.yml` and `compose.yml` reads the runner from the variable `CI_RUNNER`:

```yaml
runs-on: ${{ (github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository) && vars.CI_RUNNER && fromJSON(vars.CI_RUNNER) || 'ubuntu-latest' }}
```

This repository does not set the variable, so those jobs run on GitHub-hosted `ubuntu-latest`. A repository that wants
its own self-hosted runners sets it to a JSON label array:

```sh
gh variable set CI_RUNNER --body '["self-hosted","my-label"]'
```

Delete it (`gh variable delete CI_RUNNER`) to go back to hosted runners. A pull request from a fork gets
`ubuntu-latest` whatever the variable says, and its jobs are skipped where the run can see that the variable is set.
GitHub does not pass variables to fork pull requests, so they usually run. With runners of your own, also review the
repository's settings for pull requests from forks. Each job has a `timeout-minutes` so a stuck job cannot hold a runner.

## Running the selection locally

```sh
python3 scripts/ci/affected.py --format table              # against origin/main
python3 scripts/ci/affected.py --base main --head HEAD     # JSON
python3 scripts/ci/affected.py --files-from - <<< 'packages/pricing/src/eap_pricing/x.py'
```

The tests for the script and the workflow shapes are `tests/deploy/test_ci_affected.py` and
`tests/deploy/test_workflows.py`; the shard script's are `tests/ci/test_shard.py`.
