# Supervision: Bots that manage workflows

A **Bot** is a long-lived agent that supervises **Routines**:

| Part | What it is |
| --- | --- |
| The agent | One agent with a home conversation and [working memory](../guides/agents.md#memory) |
| Routines | Published [workflows](../guides/workflows.md) and their [schedules](../guides/schedules.md) |
| The loop | The Bot writes and changes workflows, activates them, the workflows run agents, and the Bot reads the results and reports |

Nothing about a Bot is a separate resource: it is an agent marked with a [`bot` section](../guides/agents.md#bots),
with the `workflows.manage` tool and, if the defaults are not what you want, a `supervision` section. The mark is what
`GET /api/v1/agents?kind=bot` lists; the capability and the settings below work the same on any agent that has them.

```json
{
  "name": "News desk",
  "model": {"provider": "litellm", "name": "qwen3.8"},
  "instructions": "Keep the morning routine healthy and report what needs me.",
  "tools": ["workflows.manage"],
  "memory": {},
  "bot": {"icon": "📰", "summary": "Keeps the morning news routine healthy."},
  "supervision": {"change_approval": "first_publish", "digest": {"time": "08:30", "timezone": "Asia/Taipei"}}
}
```

## A Bot needs a model that calls tools

A Bot does everything through tools, so its model must call them. On one that does not, the Bot answers in prose (often
that, as an AI, it cannot do this) and no workflow is ever read or changed. Publishing warns with
`model_cannot_call_tools` or `model_tool_calling_unknown`; see [Models and tools](../guides/agents.md#models-and-tools).

## What the capability gives

`workflows.manage` is a built-in tool (the deployment must allow it in `EAP_ALLOWED_TOOLS`). It describes what a
workflow may use and brings these tools:

| Tool | What it does | Can ask a person |
| --- | --- | --- |
| `workflows__list`, `workflows__get` | The workflows the run may read; `mine` marks the ones the agent created | no |
| `workflows__runs`, `workflows__run_detail` | [Why runs failed](#why-a-run-failed): recent runs, the failing step, its error code and class | no |
| `workflows__ask_architect` | [Hand a problem in a workflow's definition to the Architect](#handing-a-problem-to-the-architect), which saves a fixed draft, with any agent the fix needs | no |
| `workflows__save_draft` | Create a draft, or replace one | no |
| `workflows__validate` | The checks and warnings of a publish, publishing nothing, and whether it would ask | no |
| `workflows__publish` | Publish the draft; with `publish_agents: true` also [the draft agents it runs](#publishing-the-workflows-draft-agents) | yes |
| `workflows__schedule_list` | Schedules | no |
| `workflows__schedule_create`, `workflows__schedule_resume` | Activate a schedule | yes |
| `workflows__schedule_pause`, `workflows__schedule_delete` | Stop a schedule | no |
| `workflows__run_now` | One run of the latest published version | only when its input names a secret |

Drafts are written in the [Architect](../architect.md)'s workflow format and checked against the same allowlist: the
tools, models, workflows and agents the Architect may use (an agent step names an agent the Architect made). A draft
that someone else changed is not replaced until the person says so.

The Architect cannot grant `workflows.manage` to an agent it creates, and it is not a workflow step. A person adds it,
in the editor or through the API.

## What a Bot is told

An operator writes the job in the agent's instructions; the platform writes the facts. Every agent that lists
`workflows.manage` gets one fixed block appended to its instructions at run time, so what it believes about the platform
stays true as features land. The block is plain English, delimited by `<supervision_facts>` tags and carries a short
version id (the first 12 characters of the SHA-256 of its text), and it says:

- **What the Bot can do:** read (`workflows__list`, `get`, `runs`, `run_detail`, `schedule_list`) and change
  (`save_draft`, `validate`, `run_now`, `ask_architect`, `schedule_pause`, `schedule_delete`); publishing and activating
  a schedule wait for a person when the platform asks; `workflows__publish` with `publish_agents: true`
  [publishes the workflow's draft agents](#publishing-the-workflows-draft-agents) with it, always behind a card.
- **What it cannot do:** create or change agents, decide an approval, see a running step's output before the step ends, cancel a run (without the `operations.propose` tool).
- **Proposing** (only with the `operations.propose` tool): that `operations__find` lists what it may
  [propose as a card](operations.md), with each operation's tier (the block names no operation itself, so the list can grow
  without the text changing); that nothing changes until a person approves; that a card may ask the person for a value, a
  pick of a stored secret or a file, which the Bot never sees or sends (a value in its arguments is refused); that a tier 3
  proposal needs the person it acts for, signed in, within an hour; and not to propose the same change again at once after a
  denial. An agent with that tool and not `workflows.manage` gets the block too.
- **What the Architect can do:** draft and publish workflows and agents (a publish waits for a person) and test
  expressions in the platform's JMESPath dialect; a workflow definition problem, a new agent or an unproven expression
  goes to it with `workflows__ask_architect`, which saves drafts only.
- **Where facts about runs come from:** only `workflows__runs` and `workflows__run_detail`. A failure, a timeout or a
  provider outage is never asserted without a run record; a `model_provider`, `external_service` or `platform` failure is
  [reported plainly and nothing is changed](#why-a-run-failed).
- **Approvals belong to the person:** after a call that opens a card the Bot waits and never routes around it.
- **The JMESPath filter-scope rule and `root()`:** a name inside `[?...]` or on the right of a projection is read from the
  element, so a sibling key needs `root()` ([`json.query`](../tools/json-query.md#scope-inside-filters)).

The text is a pure function of the installed release: no call to the control plane, no step or event, the same bytes for
every worker of one image and on every replay. It is appended after the instructions (and after the Architect's own
[platform facts](../architect.md#the-system-context-and-provenance) for an agent that has both), is never stored in
`runs.messages`, and does not depend on the tenant. It cannot be switched off or edited per agent: put the Bot's job,
tone and limits in its instructions, and leave the platform's facts to the platform.

## Who the tools act as

The tools run in the worker and every call goes to the API, which decides it as the **starter of the run**. A run an
API key started, itself or through a run it started, acts with **that key's** rights as they are now
([API keys in the policy path](../iam.md#api-keys-in-the-policy-path)), never with those of whoever made the key. Any
other run acts for the person who started the run at the top of its chain.

| Started by | May read | May change |
| --- | --- | --- |
| A person (Studio, the API) | what they may | what they may now, by their current roles; a viewer changes nothing |
| A tenant API key | with `mcp` or `manage` | with `manage`, within the key's allowlists; publishing also needs `publish` under `openfga` |
| A personal API key | with `mcp` or `manage`, as far as its owner may | the same, narrowed to the key's scopes |
| A revoked or expired key | nothing | nothing |
| A schedule or a webhook (nobody) | what the policy engine allows | nothing (`no_actor`) |
| An evaluation | as above | nothing (`eval_run`) |

So a routine that runs on a schedule can look at results, and changes happen in a conversation a person (or a key with
`manage`) started. What `run_now` starts stays that person's or key's. Every change and every refused change leaves an
audit row, `agent_workflow.<action>`, naming the run (and the key). Newly used MCP servers, secrets and connections still need
[agent-bound grants](../iam.md#agent-and-workflow-grants): the approval card of a publish lists them and an admin's
approval grants them. A `secret:<name>` in a draft stays a reference; these tools never read a value.

## Why a run failed

| Tool | Answers |
| --- | --- |
| `workflows__runs` | The newest runs of one workflow (`limit` 1 to 50, default 20; filters `status` and `since`): status, times and, for a failed run, its `failure`. `more` says older ones were left out. `summary` is below |
| `workflows__run_detail` | One run: its `failure`, the step timeline (the last 100 step executions; `truncated` says earlier ones were left out) with each step's status, times and, for a failed one, `error_code`, `error` and `classification`, and the workflow's `summary` |

A `failure` is `step_id`, `step_type`, `tool_id`, `error_code`, `classification` and `error`. A failed loop names the
body step that failed. `error` is the platform's own short message, with credential-shaped text redacted: a tool's own
words, a child run's message and a refused call's detail are left out. Neither tool returns step inputs or outputs. Both
read what the run acts for may [read](#who-the-tools-act-as): a run of a workflow it may not read, and an agent run, are
`Run not found`. They never ask a person and change nothing.

`summary` counts the workflow's failed runs in the last 24 hours and 7 days (`failures_24h`, `failures_7d`), the
`consecutive_failures` since its last success (at most 50 are read), whether those failures share one class
(`latest_failures_share_classification`) and the newest one's class (`latest_classification`). A cancelled run is neither
a failure nor a success, and an evaluation's case runs are not counted.

The **platform** computes the class from the stored error code and error text, never a model:

| Class | Means | Examples |
| --- | --- | --- |
| `model_provider` | A model or embedding service is down, silent, refusing the credential or rate limiting | model HTTP 5xx, 401, 403, 404, 429, a timeout, every fallback failed |
| `external_service` | The target of an `http.request` or MCP call answered with an error or could not be reached | `http_timeout`, `http_connect_failed`, an unavailable MCP server, a step reading the output of a request that was answered 4xx or 5xx. A write whose answer is lost is not here: the run is `needs_attention` with `side_effect_outcome_unknown`, class `platform` |
| `platform` | The worker, the database or the deployment | `run_stranded`, `internal_error`, `run_not_started`, an MCP server the platform cannot run |
| `workflow_definition` | The workflow itself | validation, a `$ref` that does not resolve, a schema mismatch, tool arguments, a step or loop limit, an unknown tool or agent |
| `approval_or_input` | A person or the run's input stopped it | an approval denied or timed out, invalid input, a blocked input |
| `unknown` | The record does not say | any other code; a model refusing a request as invalid (HTTP 400, 413, 422) |

Changing a workflow cannot fix a `model_provider`, `external_service` or `platform` failure: a Bot reports it.
`GET /api/v1/runs/{run_id}` carries the same `failure` on a failed run, and Studio's run view names its class.

## Handing a problem to the Architect

A Bot follows the class:

- `model_provider`, `external_service`, `platform`: **report it** plainly (which workflow, which step, the error code,
  how many recent failures) and change nothing. A model server that does not answer is "the model provider is down", not
  a reason to redesign the workflow.
- `workflow_definition`: hand it to the [Architect](../architect.md), or fix it with `workflows__save_draft`.

`workflows__ask_architect(workflow_id, problem, run_id?, confirm?)` is a change: the run must act for a person or an API
key with `manage`, who may `edit` the workflow and `run` the Architect. The platform decides before any model runs:

| Refused with | When |
| --- | --- |
| `infrastructure_failure` | The failure is `model_provider`, `external_service` or `platform`: the failure of `run_id`, or, without one (or when that run did not fail), the failure of the workflow's newest ended run. No Architect run is started |
| `architect_unavailable` | The tenant's built-in Architect is not set up (a person opens the Architect page once) or is archived |
| `archived`, `no_draft`, `not_found`, `forbidden` | As for `workflows__save_draft` |

A draft with unpublished changes the Bot did not make answers `needs_confirmation` until it is called with
`confirm: true`, as `workflows__save_draft` does.

Otherwise the Architect's latest version runs as a **child run** of the call, the way an
[agent as a tool](agent-tools.md) does (at most 10 minutes, at most 3 hand-offs per run), so it acts for the same person
or key. The platform writes its task: the workflow's draft, the failing run's class, step and error, the recent failure
counts and the Bot's `problem`, marked as data. In this run the Architect has its read tools and two draft saves:

- `architect__save_workflow` for **that workflow only** (`handoff_scope` for any other id).
- `architect__save_agent`, so a fix that needs a new agent (a step that borrows another persona's agent, say) is drafted
  in the same hand-off and the workflow draft names it. A workflow draft may run a draft agent. The platform decides
  what may be written when it hands over (`agent_scope`): new agents, when the person or key may create one; and the
  agents the workflow runs that they may edit and that hold nobody's unpublished changes (a never-published draft may be
  revised). Everything else is `handoff_scope`, and an agent edited by hand is never overwritten.

It has no tool that publishes, schedules, restores or archives, and no
[control plane](../architect.md#what-the-architect-can-operate). A workflow that has no Architect id gets one, so the
Architect's tools can name it. The Architect writes the whole draft in its [workflow format](../architect-format.md), so
review the changed steps before publishing.

The result is `status` (`drafted` when the workflow or an agent was saved, else `unchanged`), `architect_run_id`,
`architect_said`, `changed` (the workflow's draft) and, for a change, `draft` (the revision and the step ids added,
removed and changed against the published version). When agents are involved:

| Field | What it says |
| --- | --- |
| `agents` | Each agent the hand-off saved: `id`, `slug`, `name`, `change` (`created` or `changed`), `published` (is that saved draft live: false after a hand-off, which publishes nothing), `published_version` (what runs now, if any), `used_by_workflow`, `tools` and `studio_url` |
| `unpublished_agents` | The agents the workflow draft runs that have no published version |
| `next_step` | What a person has to do, in words the Bot passes on, with Studio links (absolute when `EAP_STUDIO_URL` is set) |

`publish_card` is the `workflows__publish` call that opens the ordinary [approval card](#when-a-person-is-asked), with
its `args` and reasons. The next publish after a hand-off **always asks a person**, under `first_publish` too. When the
draft runs agents that have no published version, the card's `args` say `publish_agents: true` and approving it
[publishes them with the workflow](#publishing-the-workflows-draft-agents). There is **no card**, and a person publishes
in Studio instead, when:

- the hand-off saved a new draft of an agent that **already has a published version**: publishing the workflow would run
  the old one, and `publish_agents` never touches a published agent. A person publishes that draft on the agent's page,
  then publishes the workflow (in Studio, or on the card of a `workflows__publish` the Bot makes after that);
- the person or key the run acts for may not publish one of the unpublished agents: someone who may publishes the
  workflow in Studio with **Publish these agents too**.

A child that failed answers `architect_failed` with what the drafts are now.

An [import's open items](../workflows/import.md) are resolved by a narrower run: it saves the one workflow and no agent,
since it reads text from a third-party file.

## Publishing the workflow's draft agents

A workflow goes live only when every agent its steps run has a published version
([Publishing with draft agents](../workflows/authoring.md#publishing-with-draft-agents)). `workflows__publish` takes
`publish_agents` (default `false`). Without it, a draft that runs an unpublished agent is refused with
`agent_not_published`, and the message says to call again with `publish_agents: true`. With it, the call publishes, in
one transaction, the drafts of the agents the steps run that have no published version (the set Studio's **Publish these
agents too** publishes), then the workflow. If anything is refused, nothing is published. A newer draft of an already
published agent stays a draft. The result adds `published_agents` (`agent_id`, `slug`, `name`, `version`).

- **A person always decides.** With at least one agent to publish there is an [approval card](#when-a-person-is-asked),
  whatever `change_approval` says.
- **The card** names each agent (name and slug) with its model, built-in tools, MCP servers, secrets and connections, and what the
  approval would newly [grant](../iam.md#agent-and-workflow-grants) to it. The card's `grants` line sums that up; when
  there is something to grant, only an admin can approve.
- **What the approval covers:** the workflow draft and each of those agent drafts. When any of them changes after the
  card was shown, the call is refused with `changed_since_approval` and has to be asked again.
- **Who may:** the run's person or key, and the person who approves, each need `publish` on every one of the agents (and
  `run` on the workflows an agent may call), as for a publish of that agent in Studio.
- **Records:** each agent version has `created_via` `agent:<bot>:<run>:workflow:<id>` and its own `publish_version` audit
  row, beside the workflow's `agent_workflow.publish` row; both name the run and the approved tool call.

## When a person is asked

The question is the ordinary [tool approval](../guides/approvals.md): the run waits, the card is in the chat and in the
Approvals inbox, and [AG-UI](../ag-ui.md) clients get `RUN_FINISHED` with an interrupt. With no decision before the
timeout (`approvals.timeout_hours`, else 24 hours) the call counts as denied.

Who may answer is the platform's one [approval rule](../iam.md#approvals): a person with `approve` on the agent who also
holds the card's right on the workflow (`publish`, or `run` for a schedule or a run), or an API key with
`approvals:own`, only for a run that same key started. The agent's run can never answer its own card.

The API decides, not the prompt: it is asked before the card is opened, and checks again when the call runs, against
the recorded decision and the exact draft (or published version and schedule) the card showed; with `publish_agents`,
each agent draft too. A draft that changed
after the card was shown is refused (`changed_since_approval`) and has to be asked again.

| `change_approval` | Publishing or activating asks |
| --- | --- |
| `every_change` (default) | every time |
| `first_publish` | until the agent's first publish of a workflow it created has been approved; after that, edits and activations of that workflow apply without asking |

Under `first_publish` the agent still asks for a workflow it did not create (including one it only edits), for its
first publish even when a person already published the workflow by hand, and when someone else changed the draft after
the agent saved it. A draft test run of the agent always asks.

### Always asked: a change that widens what runs can use

Whatever `change_approval` says, a person decides a publish that
[publishes draft agents](#publishing-the-workflows-draft-agents). A person also decides when the version that would go live (with the workflows it runs as
sub-workflows) has any of these that the latest published version does not:

- a secret, an MCP server or a built-in tool (`workflow.return` uses nothing and does not count);
- a host an `http.request` step reaches, or a known secret sent to another host;
- an agent or agent version, or a sub-workflow or sub-workflow version, that it runs;
- a URL, host or secret name, or the `headers` or `query` of an `http.request` step, computed at run time and new or
  written differently;
- any change to a workflow that has a step waiting for a person;
- something an approval would newly grant ([agent-bound grants](../iam.md#agent-and-workflow-grants)).

Activating a schedule and `run_now` also ask when their input names a secret.

Not counted: a different method, path or body on a host already used, different arguments of a tool already used, and
the model an evaluate step judges with.

### Never asked

Saving a draft, reading, validating, pausing a schedule and deleting a schedule.

## Settings

| Field | Values | Default | Today |
| --- | --- | --- | --- |
| `change_approval` | `every_change`, `first_publish` | `every_change` | enforced |
| `notify_on` | any of `attention`, `failure`, `approval_needed` | all three | stored and shown |
| `digest` | `null`, or `{"time": "HH:MM", "timezone": "<IANA name>"}` | `null` | stored and shown |
| `on_failure` | `{"mode": "notify_only"}`, or `{"mode": "pause_after", "failures": 1..20}` | `notify_only` | stored and shown |

A section that only says the defaults is the same as no section, and no section is left out of the stored spec, so an
existing agent keeps its exact JSON and `spec_hash`. In Studio the settings are the **Supervision** section of the
editor's Tools step.

`notify_on`, `digest` and `on_failure` are for what builds on this: supervision queries, automatic pausing, the daily
digest and a Bot backend. Setting them changes nothing yet.

## The Routine output convention

Later supervision features read the output of a Routine's run in this shape. Write new routines to end with it (a
`workflow.return` step, and `output_schema` on the workflow if you want it checked):

```json
{"status": "attention", "summary": "Two feeds returned nothing since yesterday.", "items": [{"feed": "markets"}]}
```

| Field | Meaning |
| --- | --- |
| `status` | `attention`: a person should look. `nothing`: it ran and there is nothing to report. `failed`: it could not do its job |
| `summary` | One or two sentences a person can read on their own |
| `items` | A list of the things the summary is about; empty when there is nothing. The shape of an item is the routine's own |

Nothing enforces or reads this yet.
