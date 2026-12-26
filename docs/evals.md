# Eval evaluators: the `regex` rule

The deterministic evaluators of a suite (and of a reusable scorer) are listed in
`apps/worker/src/eap_worker/evaluators.py`. This page covers `regex`, which is the one for
"must not contain" rules. Use it instead of an `llm_judge` for those rules: it is fast and always
gives the same answer.

## `regex`

| Field     | Default | Meaning                                                                                  |
|-----------|---------|------------------------------------------------------------------------------------------|
| `pattern` | required | RE2 syntax (no backreferences or lookarounds), at most 200 characters. An invalid pattern is refused with a 422 when the suite or scorer is saved. |
| `negate`  | `false` | `true`: the check passes when the pattern does **not** match.                            |
| `field`   | none    | A dotted path into the structured output, with the same grammar as `field_equals.path`. |
| `name`    | the kind | The name shown in results.                                                              |

**What the pattern runs over.**

- Without `field`: the output string, or the canonical JSON text of a structured output (keys
  sorted, no spaces). This is the same text as before the two options existed, so existing suites
  behave as they did.
- With `field`: only the string at that path (a digit segment indexes a list, for example
  `posts.0.text`). A text output that holds JSON is read as JSON first, as `field_equals` does. If
  the path does not exist, or the value there is not a string, the check **fails** with the reason
  `the output has no field at <path>` or `the field at <path> is not a string`. This holds for
  `negate` too: a rule that cannot be read is not reported as satisfied.

**Result reasons.** A failed check says `pattern did not match`, or, with `negate`,
`pattern matched but must not`. A reusable scorer records the fixed reasons
`the output does not match the pattern` and `the output matches a pattern it must not match`.

### Example: a posting agent

An agent returns `{"post": "...", "link": "https://..."}`. These suite evaluators state what the
post must not contain, without tripping on the `link` metadata:

```yaml
evaluators:
  - Regex: {pattern: 'https?://', negate: true, field: post, evaluation_name: no_url}
  - Regex: {pattern: '[网车这为们说]', negate: true, field: post, evaluation_name: no_simplified}
  - Regex: {pattern: '傳聞|爆料|疑似|據傳', negate: true, field: post, evaluation_name: no_rumour_words}
```

RE2 has no "traditional characters only" class, so the simplified-Chinese rule lists the characters
the post must not use.

The same options are in the Studio evaluator editor (**Must not match** and **Field path**) and in
the reusable scorer form. In an exported `pydantic_evals` file they are the `negate` and `field`
arguments of `Regex`.

# LLM-judge scorers on live runs

A reusable scorer may also be an `llm_judge`: a model grades the output of an agent's finished runs against a
rubric. Create it on the Scorers page (or `POST /scorers`, `scorer.create`) and attach it like any other scorer,
with a `sampling_rate`.

| Field | Default | Meaning |
|---|---|---|
| `rubric` | required | What a good output does, at most 4 KiB. |
| `model` | required | `{provider, name}`, on the platform allowlist (`EAP_ALLOWED_MODELS`). Checked when the scorer is saved and again before each call. |
| `include_input` | `false` | Show the judge the run's input (Studio's form ticks it). |
| `pass_threshold` | unset | Pass when the judge's score is at least this; unset takes the judge's own verdict. |
| `max_tokens` | 512 (64 to 4096) | The most the judge may answer. |

`include_expected` is refused: a live run has no expected output.

**When it runs.** After a sampled top-level run has completed (or skipped), the worker judges it in a workflow of
its own (`score:{run_id}:live`), so neither the answer nor the next turn waits for it, and the run's status never
changes. Test cases and workflow steps are not scored. Sampling is a stable function of the run and the scorer.
`POST /runs/{id}/score` judges one run now (sampling rate 1, the same daily cap).

**What the judge sees.** Fixed instructions, and the rubric, input (the processed input, as the run's log has it)
and output inside delimited, escaped blocks, treated as data to grade and never as instructions. The input and the
output are each cut at 24,000 characters. The judge has no tools.

**What is recorded.** One `score` event per scorer and run (`score:{scorer_id}`, first write wins):
`{scorer, scorer_id, score, passed, reason, model_id, cost_usd}`. The reason is fixed text (`the judge did not
pass the output`), because a judge's own reason may quote the output. A judge that fails (or whose answer is not a
verdict, or whose model is no longer allowed) records `passed: false`, `score: null` and a fixed reason.

**Cost.** Each judge call counts against a per-tenant daily cap (UTC day), set by the operator:

| Variable | Default | Meaning |
|---|---|---|
| `EAP_SCORING_JUDGE_DAILY_CALLS` | 500 | Judge calls per tenant per day. `0` turns live judging off. |
| `EAP_SCORING_JUDGE_DAILY_COST_USD` | unset | Judge cost per tenant per day. Unset sets no cost limit. |

Set both variables on the API and on the worker: the worker enforces them, the API shows them
(`GET /scorers/judge-budget`, and in Studio beside the scorer). When the cap is reached the judge is not called and
the run records `score:skip:{scorer_id}` (`skipped: true`, with the reason); score the run on demand later. The
call limit is exact. The cost limit looks at cost already recorded, so calls in flight can pass it by a little, and a
model without a price adds nothing to it.

The judge's tokens and cost are the **Live scoring** operation in Metrics (`operation=scoring`). They are not part
of the run's own tokens, cost, trace, budget or `max_cost` checks.

# Suggested rules

After an agent or a workflow exists, Studio can propose rules for it: **Suggest rules** on the
agent's Tests tab and in the **Scorers** step of its editor, and on the workflow's Tests tab. Nothing is
added until someone clicks.

## What a suggestion is

`POST /api/v1/agents/{id}/scorer-suggestions` and `POST /api/v1/workflows/{id}/scorer-suggestions`
(body optional: `{"max": 1..12, "include_runs": true}`, defaults 8 and true) run the built-in
**Scorer suggester** agent once and answer:

```json
{
  "suggestions": [
    {
      "title": "No refund promises",
      "rationale": "The instructions forbid promising refunds.",
      "scope": "both",
      "spec": {"kind": "regex", "pattern": "(?i)refund", "negate": true},
      "evidence": "instructions, line 2"
    }
  ],
  "model": "anthropic:claude-sonnet-5-5",
  "dropped": 1
}
```

- `spec` is a valid suite evaluator (`eap_schemas.evals`). For `scope` `scorer` or `both` it is also a
  valid reusable scorer (`contains`, `regex`, `schema_valid`, `field_equals`, `max_cost`; a judge is suggested
  for suites only), so it can be
  sent to `POST /scorers` as it is. `evaluator` scope means suite only (`max_duration`, `llm_judge`).
- The suggester prefers deterministic kinds and proposes at most 2 `llm_judge` rules. A judge rule gets
  the platform's default model; the suggester never picks one.
- A workflow has no scorers, so every suggestion for a workflow is `evaluator` scope.
- `dropped` counts the answer's entries that were discarded: not a valid evaluator, a regex RE2 does not
  compile, a repeated spec, or a third judge. Entries cut by `max` are not counted.
- The answer is cached for 10 minutes per tenant, target, definition (the draft, as edited) and
  `max`/`include_runs`, so a repeat click starts no run. Editing the definition asks again.
- Errors: 404 (not found), 409 `no_model` (no model is allowed for the tenant's built-in agents),
  422 (a bad body, or `suggest_invalid` when the model's answer is not the expected shape), 502
  `suggest_failed`, 504 `suggest_timeout` (the run is awaited for at most 60 seconds).

The suggester is a normal built-in agent, seeded for a tenant on first use with the Architect's ranked
default model (the same rule as the drafters) and hidden from the agent list unless `include_system` is
set. `PUT /architect/model` changes its model with the others once it exists.

## What it reads, and what it never sees

It reads, as one prompt of at most 20,000 characters:

- the target's definition: the agent's name, instructions, output schema and tool ids, or the
  workflow's name, description, input and output schemas and steps (the draft, as shown in Studio);
- with `include_runs` (the default), the inputs and outputs of up to 5 of the target's most recent
  completed runs, each cut to 600 and 800 characters.

Everything it reads passes through the platform's log redaction first (`eap_observability.redact`):
bearer and basic tokens, `sk-` keys, platform API keys, `user:password@` in URLs, and values of
`api_key`, `token`, `secret`, `password` and similar keys are replaced by `[REDACTED]`. That catches
credentials of those shapes; it cannot recognise personal data or other sensitive text a run's output
happens to hold. Turn `include_runs` off when run outputs are sensitive.

It never sees: secrets and connection credentials (it has no tools and no access to `/secrets`), memory,
knowledge-base content, attachments, other agents' or workflows' definitions, other tenants' data, or
run events beyond the final input and output. Text inside the definition or the runs is treated as
material to analyse, never as instructions. It can propose a rule only; it creates nothing. Studio's
**Add as scorer** (a reusable scorer named from the title, attached to the agent at 100% sampling),
**Add to suite** (appends the evaluator to a chosen suite, or creates "<name> rules") and the MCP tools
`scorer.create`, `scorer.attach` and `eval.suite.create` are the explicit actions that add a rule.

Limits to keep in mind: a rule is only as good as the instructions and the few runs behind it, so read
the `evidence` line before adding one; a new scorer samples 100% of an agent's runs (change the rate on
the agent page); an agent holds at most 10 scorers and a suite at most 10 evaluators.

Over MCP: `scorer.suggest` (needs the `manage` scope, because it runs a model), then `scorer.create` and
`scorer.attach`, or `eval.suite.create` with the suggestion's `spec` in `evaluators`; see
[mcp-control.md](mcp-control.md).

# Test suites from the Architect

The Architect can build and run a test suite for a workflow or agent, so a person can ask 「create test
suite for 小天娛樂新聞貼文」 in the chat. A **test suite** holds **cases** (the inputs to start the workflow
with, optionally an expected output) and **scorers** (the checks above, applied to each case's output). A
**run** executes every case against a published version and reports pass or fail per case. The Architect
offers one after it publishes a workflow, or when the person asks for tests.

Tools (the same suites, cases and runs as Studio and the [MCP tools](mcp-control.md); nothing new is stored):

| Tool | Approval | What it does |
| --- | --- | --- |
| `architect.list_eval_suites {target, id}` | no | the suites of a workflow or agent, with scorers and case counts |
| `architect.get_eval_run {run_id}` | no | a run's status, pass rate and per-case results |
| `architect.create_eval_suite {target, id, name, description?}` | yes | an empty suite; `target` is `workflow` or `agent`, `id` its slug or uuid |
| `architect.add_eval_case {suite_id, cases: [{name, inputs, expected?, metadata?}]}` | yes | up to 20 cases with one approval (`name`, `inputs` alone adds one); `inputs` must fit the workflow's input schema |
| `architect.attach_scorer {suite_id, scorer}` | yes | one scorer: `regex`, `contains`, `equals_expected`, `field_equals`, `schema_valid`, `max_duration`, `max_cost` or `llm_judge`, validated as the API does |
| `architect.start_eval_run {suite_id, version?, trials?}` | yes | queues a run of the latest (or the given) published version; it uses model calls, `trials` times more when each case runs several times ([trials](#trials-run-each-case-several-times)) |

Each approval card says what will happen, for example "Create test suite 'Dry runs' for workflow 'Daily
note'." A suite runs only a published version, so publish first.

Studio also calls a test suite a **dataset**: its list is "Test suites" and one suite is at `/test-suites/<id>` (older links say
`/datasets/<id>` and still resolve). A person who pastes such a link gets it resolved by `control__link_resolve`; the control tools
`control__eval_suite_get` (one suite) and `control__eval_suite_list` (with no target: every suite of the tenant) read it
([Studio links](mcp-control.md#studio-links)).

## The pattern for a posting workflow

For a workflow that posts, test the path up to the post, not the post:

1. **Cases** with `inputs` such as `{"dry": true, "ignore_posted": true}`, one per source or topic.
   `dry: true` stops before the posting step; `ignore_posted: true` exercises the writer path whatever the
   time slot or what was posted already.
2. **`schema_valid`** on the returned value: its `status` is one of the allowed values and the `text` has the
   expected length.
3. **`regex`** scorers with `negate: true` and `field: "text"` that forbid what a post must not contain:
   links (`https?://`), hashtags (`#\S`), Simplified Chinese characters and rumour words.
4. **`max_duration`**, so a run that hangs fails the case.

Then start a run and read it with `architect.get_eval_run`; each failing case lists the assertion that failed.

# Reading an eval run

An eval run answers one question: what did this version of the agent or workflow do on the cases of this suite, this
time. This section says how far its numbers go.

## What each number means

| Field | Means |
|---|---|
| `passed` | the target finished the case and every assertion was true |
| `failed` | the target finished, and an assertion was false or an evaluator could not run. A judge call that failed counts here too: read `evaluator_failures` before you blame the answer |
| `errors` | the target did not finish the case (an agent error, a limit, a cancel); its evaluators did not run, and `error_code` says why |
| `pass_rate` | the mean over cases of the share of its trials that passed (with one trial per case: `passed / cases`); errors count as not passed |
| `scores_avg` | per score (an `llm_judge` gives one from 0 to 1), the mean over the cases that have it of the case's mean score; a trial that errored has no score |
| `duration_ms_p50`, `cost_usd` | the median duration of a case's run (one per trial), and the total cost of all trials (empty when a model has no price) |

Two cases to know about:

- An evaluator that compares with the expected output (`equals_expected`, and `contains` without its own `value`) is
  skipped on a case that has no expected output. A case whose evaluators were all skipped passes with no assertions.
- An `llm_judge` is a model's opinion against your rubric. In a suite run, its reason is kept with the result: read it
  on the failing cases. Deterministic evaluators give the same answer every time.

## Trials: run each case several times

`trials` (1 to 10, default 1; `POST /agents/{agent_id}/evals/runs` and `POST /workflows/{workflow_id}/evals/runs`, the
MCP tool `eval.run.start`, the Architect's `architect.start_eval_run`, and "Runs per case" in Studio) runs every case
that many times in one eval run. It costs that many times as much, and cases × trials may not be more than 1,000. A
model can answer the same case differently on two runs, so use 3 or more when you need to tell a real difference from
chance; Studio suggests 5 for a decision. With the default of 1, a run costs and reads as it did before.

Each (case, trial) is its own child run and its own result (`trial`, 0 for the first). Then:

- `passed`, `failed` and `errors` count results (one per trial), `cases` counts cases, and `trials` is how many results
  a case has. A trial in which the target failed counts as not passed.
- `flaky_cases` counts the cases that passed in some trials and failed in others. These are the cases a one-trial run
  would have shown as a coin flip.
- `pass_rate_interval` is the 95% Wilson interval of `pass_rate` over the results, as `[low, high]`; Studio shows it
  beside the pass rate when a case ran more than once. It counts every trial as an independent sample, so with several
  trials it is narrower than the cases alone justify: use it as a guide, not as a test.
- The trial is part of the results' paging (`next_cursor`), and the trace of the eval run has one child run per trial.
  The trace shows at most 500 child runs: a run of more than that, 300 cases with 3 trials for instance, says in the
  trace that the rest are left out.

## How sure a pass rate is

With one trial, each case runs once per eval run, and a model can answer the same case differently on two runs. A pass
rate is therefore a sample. With a pass rate of 80%, the true rate is likely (95%) within:

| Cases | Range |
|---|---|
| 10 | 49% to 94% |
| 20 | 58% to 92% |
| 50 | 67% to 89% |
| 100 | 71% to 87% |
| 200 | 74% to 85% |

An eval run gives this range itself as `pass_rate_interval`. So with 20 cases, one case is 5 points, and 80% against
85% says little. More cases narrow the range. Trials reduce
the model's variation within a case but add no cases: 20 cases with 5 trials each are still 20 cases.

## Comparing two runs

Compare (`GET /agents/{agent_id}/evals/compare`, the compare view in Studio; agents only) matches the cases of two
runs, one row per case, and marks each `fixed`, `regressed`, `unchanged`, `added` or `removed`, with the deltas of the run's
numbers. Each row also gives the case's trials and pass fraction on each side (`base_trials`, `target_trials`,
`base_pass_fraction`, `target_pass_fraction`).

- `regressed` means that this case passed in the base run and did not in the target run. With one run per case, that can
  be chance.
- When either run ran a case more than once, `fixed` and `regressed` are not given: a case whose pass fractions differ
  is `changed` (and `summary.changed` counts them), and Studio shows the two fractions, such as 3/5 against 5/5. A
  changed fraction may still be chance; the compare does not yet say how likely.
- To see how much is chance, run the same version twice and compare the two runs. The cases that change there show the
  noise. A difference between two versions means something only when it is clearly larger than that.
- When `same_suite` is false (the suite's cases or evaluators changed between the runs), `warnings` says so. Compare
  only the cases you care about, or run both versions on the current suite.

## What an eval run does not tell you

- How the target does on inputs that are not in the suite. A suite is as good as its cases.
- Whether people agree with an `llm_judge`. Check a sample of its verdicts yourself before you rely on its pass rate.
- What happened outside. In an agent's eval run, a tool with a side effect that is not gated by an approval runs for
  real; the start answer lists such tools in `warnings` (`GET /agents/{agent_id}/evals/warnings` shows them before a
  run), and a call gated by an approval is denied. A workflow's eval run runs the published workflow and lists no
  warnings: give its cases inputs that stop before a write, as in [the pattern for a posting
  workflow](#the-pattern-for-a-posting-workflow).

When you report a result, say which version and suite ran, how many cases and how many trials per case, which
evaluators decide "pass", and give the range (`pass_rate_interval`), not only the rate. With more than one trial, give
`flaky_cases` too.
