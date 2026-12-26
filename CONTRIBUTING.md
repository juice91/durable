# Contributing to Durable

Thank you for your interest in contributing to Durable! This document covers how to set up the development environment, run tests, and contribute code.

## Table of Contents

- [How this repository is developed](#how-this-repository-is-developed)
- [Setup](#setup)
- [Running Tests and Checks](#running-tests-and-checks)
- [Contributor License Agreement](#contributor-license-agreement)
- [Branch and Commit Conventions](#branch-and-commit-conventions)
- [Pull Request Requirements](#pull-request-requirements)

## How this repository is developed

- Day-to-day development happens in a private upstream repository. Its core is published here as snapshot commits
  titled `sync: …`, so one sync commit combines many changes. [CHANGELOG.md](CHANGELOG.md) lists them by release.
- Not published: operator deployment configuration, internal planning notes and integrations that belong to one
  installation. The published code is the complete platform under Apache-2.0.
- An outside pull request is reviewed and merged here, under your name. A maintainer then applies the same change
  upstream before the next sync, so the sync keeps it.
- Open an issue first for anything larger than a small fix. The project has one maintainer, so a review can take time.
- Durable is developed with AI agents: they plan tasks in detail, write the code and the tests, and review it. One
  person owns direction and acceptance. See
  [AI-assisted development](docs/design/ai-assisted-development.md).

## Setup

### Prerequisites

- Python 3.13
- Node.js 22
- pnpm 9.15.9
- Docker (for local development database)

### Development Environment

1. **Python dependencies**

   ```bash
   uv sync --all-packages --frozen
   ```

2. **Node dependencies**

   ```bash
   pnpm install --frozen-lockfile
   ```

3. **Local Postgres (Development)**

   The development database runs via Docker Compose:

   ```bash
   docker compose -f infrastructure/docker/compose.yaml up -d
   ```

   See `infrastructure/docker/` for configuration details.

## Running Tests and Checks

### CI Checks

These workflows run on a pull request:

- `ci.yml`: import contracts, undefined names, the generated-file and workflow-layout checks, database-free unit
  tests, Studio lint, type check, build and tests, deployment files and scripts, and the website. Apart from a few checks
  that always run, only the parts a change affects run.
- `crash-tests.yml`: the crash tests in `tests/recovery`, when the change touches the Python code, the migrations or
  those tests. The two upgrade tests are skipped here.
- `compose.yml`: the Compose quick start, when the change touches it.
- `conformance.yml`: the black-box conformance cases in `conformance/` against a throwaway stack, when the change
  touches the API, the Worker, the packages, the plug-ins or the suite.
- `security.yml` and `codeql.yml`: secret, dependency, code and container scans.

No workflow here runs the other suites that need Postgres (API, run store, Worker, and some package and plug-in
tests), the two upgrade tests, or the tests against real OpenFGA and ZITADEL servers; they run only in the maintainer's
own CI. If your change touches what they cover, run them locally.

A pull request from a fork runs the workflows above on GitHub-hosted runners. A repository that sets the variable
`CI_RUNNER` skips the jobs of `ci.yml` and `compose.yml` for such a pull request, so that it never reaches a self-hosted
runner. GitHub may hold the runs of a first-time contributor until a maintainer approves them.

These are the main commands to run before pushing; `ci.yml` has the full list of suites.

#### Python checks

```bash
uv run lint-imports
```

#### Python tests (DB-free)

```bash
uv run pytest -p no:eap_db -q packages/shared-schemas/tests
uv run pytest -p no:eap_db -q packages/agent-runtime/runtime_tests
uv run pytest -p no:eap_db -q packages/kb-sources/kb_sources_tests
uv run pytest -p no:eap_db -q packages/knowledge/knowledge_tests
uv run pytest -p no:eap_db -q packages/observability/tests
uv run pytest -p no:eap_db -q packages/pricing/pricing_tests
uv run pytest -p no:eap_db -q packages/processors/processors_tests
uv run pytest -p no:eap_db -q packages/secrets/secrets_tests
```

Run a specific test path:

```bash
uv run pytest -p no:eap_db -q <path/to/tests>
```

#### Python tests that need Postgres

```bash
bash scripts/dev-db.sh up               # Docker needed; without the database these tests skip
uv run pytest -q apps/api               # or apps/worker (long), packages/run-store
uv run pytest -q tests/recovery         # the crash tests
bash scripts/dev-db.sh down
```

#### Studio (frontend) checks

```bash
pnpm -C apps/studio lint
pnpm -C apps/studio exec tsc --noEmit
pnpm -C apps/studio test
```

### Selecting Affected Tests

- **Pull requests** run only the tests affected by the change (see `scripts/ci/affected.py` and `scripts/ci/select-tests.sh`).
- **Main branch** and manual runs of `ci.yml` execute every suite that workflow has (a manual run with `full` set to
  `false` selects like a pull request).

To manually determine affected tests:

```bash
# Python affected tests
uv run python scripts/ci/affected.py

# Studio affected tests
bash scripts/ci/select-tests.sh studio
```

## Contributor License Agreement

Every contributor must sign the [CLA](CLA.md) before a pull request can be merged.

1. Open your first pull request. The CLA bot comments on it with a link to the agreement.
2. Reply on the pull request with exactly this sentence: `I have read the CLA Document and I hereby sign the CLA`
3. The CLA check turns green. (Comment `recheck` to re-run it if it does not update.)

One signature covers all of your future pull requests.

## Branch and Commit Conventions

### Branch Naming

- Use feature-branch naming: `feature/<description>`, `fix/<description>`, `docs/<description>`, etc.
- Keep branches focused and small.

### Commit Messages

We use [conventional commits](https://www.conventionalcommits.org/):

- `feat:` for new features
- `fix:` for bug fixes
- `docs:` for documentation changes
- `refactor:` for code restructuring
- `test:` for test additions/changes
- `chore:` for maintenance tasks

Example:

```
feat(api): add user authentication endpoint
fix(worker): handle timeout edge case in task processing
```

### Pull Request Requirements

- **Small, focused PRs**: one change per PR when possible.
- **Tests**: every change must include tests.
- **Documentation**: update docs if the change affects public behavior.
- **No secrets**: never commit credentials or sensitive data.

## Code Review

- All checks that run on a pull request must pass.
- At least one maintainer approval is required before merging.
- A pull request is merged into `main` with a merge commit or squashed.

## Questions?

Open an issue for questions about contributing.
