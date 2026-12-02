# Workflow templates

The platform ships a few workflows to start from. They are written by the Durable authors, licensed like the rest of the
repository, and kept in [`examples/workflows/templates`](../../examples/workflows).

## Use one

In Studio, open **Workflows → Templates** and select **Use template**. Through the API:

```sh
curl "$API/api/v1/workflow-templates" -H "Authorization: Bearer $TOKEN"
curl -X POST "$API/api/v1/workflow-templates/feed-digest/use" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{}'
```

Using a template makes **drafts**: its agents, its workflow and an eval suite. It needs the right to create agents and
workflows. Nothing is published, scheduled or triggered, and no secret is created. Each use makes new definitions in
one transaction (a failure leaves nothing); it never changes one you have. The agents get the platform's default model, or the one you send as `{"model": "provider:name"}`.

Then:

1. Replace the example addresses (`https://hooks.example.com/...`) with yours: open the workflow draft.
2. Store the secrets the template names, under **Settings → Secrets**.
3. Publish each agent, then the workflow.
4. Run the eval suite, then a run with `dry` set to true.
5. Add the [schedule](../guides/schedules.md) or the [webhook trigger](../webhooks.md) the template suggests.

A template that needs a tool your platform has turned off (`EAP_ALLOWED_TOOLS`) says so and cannot be used.

## The templates

| Id | Title | Shows | Starts | Secrets |
|---|---|---|---|---|
| [`feed-digest`](../../examples/workflows/templates/feed-digest.json) | Feed digest, approved before posting | schedule, feed reducer, agent, approval, http.request with a secret | schedule | `digest-webhook-token` |
| [`page-change-monitor`](../../examples/workflows/templates/page-change-monitor.json) | Web page change monitor | schedule, html reducer, workflow.history, branch | schedule | `monitor-webhook-token` |
| [`github-event-triage`](../../examples/workflows/templates/github-event-triage.json) | GitHub issue triage | signed webhook, classifier agent with structured output, branch | webhook | `triage-webhook-token` |
| [`api-health-check`](../../examples/workflows/templates/api-health-check.json) | API health check with one alert | schedule, on_error continue, branch, workflow.history | schedule | `alert-webhook-token` |
| [`inbound-lead-enrichment`](../../examples/workflows/templates/inbound-lead-enrichment.json) | Inbound lead into the CRM | signed webhook, structured output, approval, secret reference | webhook | `crm-api-token` |
| [`draft-judge-revise`](../../examples/workflows/templates/draft-judge-revise.json) | Draft, judge and revise | loop, two agents, structured judgement | by hand | none |
| [`batch-summarise`](../../examples/workflows/templates/batch-summarise.json) | Summarise a list | foreach, concurrency, error collection | by hand | none |
| [`metrics-report`](../../examples/workflows/templates/metrics-report.json) | Metrics report from an API | schedule, response query, json.query, agent narrative, secret reference | schedule | `metrics-api-token` |

Templates that send or change something have a required `dry` input. With `dry` true a run does everything except that
step. The feed digest and the lead enrichment also wait for a person's approval before they send.

Some things to know:

- The page change monitor and the health check remember the last run through
  [`workflow.history`](../tools/workflow-history.md), which looks back at most a week (the health check a day).
- An eval suite runs the workflow for real up to the step that would send: it fetches the sample address, so point the
  eval cases at your own addresses. The metrics report's suite needs its secret.
- Draft, judge and revise uses a second agent as its judge: the Architect format has no `evaluate` step.

## What a template must satisfy

Checked in CI for every file:

- it says it is ours under the repository's licence, names only `example.com` hosts and addresses, and holds no
  credential;
- it compiles from the [Architect formats](../architect-format.md), passes the publish checks without a warning about
  step names, uses only available capabilities and has no `todo` step;
- every step that sends or changes something is behind an approval or the `dry` switch;
- a secret is sent only to an address written in the template, never to one a run chooses;
- it publishes on a clean tenant, its eval suite passes with scripted `test:*` models without sending anything, and the
  runs against a mock network do what its summary says.

## Add one

A template is one JSON file named by its id, in the shape of `eap_schemas.workflow_templates.WorkflowTemplate`. Write it
from the scenario and the capabilities; do not copy another product's or another person's workflow. The tests are
`packages/run-store/run_store_tests/test_workflow_templates.py` and
`apps/worker/worker_tests/test_workflow_templates_e2e.py`.
