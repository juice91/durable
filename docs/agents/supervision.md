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
| `workflows__save_draft` | Create a draft, or replace one | no |
| `workflows__validate` | The checks and warnings of a publish, publishing nothing, and whether it would ask | no |
| `workflows__publish` | Publish the draft | yes |
| `workflows__schedule_list` | Schedules | no |
| `workflows__schedule_create`, `workflows__schedule_resume` | Activate a schedule | yes |
| `workflows__schedule_pause`, `workflows__schedule_delete` | Stop a schedule | no |
| `workflows__run_now` | One run of the latest published version | only when its input names a secret |

Drafts are written in the [Architect](../architect.md)'s workflow format and checked against the same allowlist: the
tools, models, workflows and agents the Architect may use (an agent step names an agent the Architect made). A draft
that someone else changed is not replaced until the person says so.

The Architect cannot grant `workflows.manage` to an agent it creates, and it is not a workflow step. A person adds it,
in the editor or through the API.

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
audit row, `agent_workflow.<action>`, naming the run (and the key). Newly used MCP servers and secrets still need
[agent-bound grants](../iam.md#agent-and-workflow-grants): the approval card of a publish lists them and an admin's
approval grants them. A `secret:<name>` in a draft stays a reference; these tools never read a value.

## When a person is asked

The question is the ordinary [tool approval](../guides/approvals.md): the run waits, the card is in the chat and in the
Approvals inbox, and [AG-UI](../ag-ui.md) clients get `RUN_FINISHED` with an interrupt. With no decision before the
timeout (`approvals.timeout_hours`, else 24 hours) the call counts as denied.

Who may answer is the platform's one [approval rule](../iam.md#approvals): a person with `approve` on the agent who also
holds the card's right on the workflow (`publish`, or `run` for a schedule or a run), or an API key with
`approvals:own`, only for a run that same key started. The agent's run can never answer its own card.

The API decides, not the prompt: it is asked before the card is opened, and checks again when the call runs, against
the recorded decision and the exact draft (or published version and schedule) the card showed. A draft that changed
after the card was shown is refused (`changed_since_approval`) and has to be asked again.

| `change_approval` | Publishing or activating asks |
| --- | --- |
| `every_change` (default) | every time |
| `first_publish` | until the agent's first publish of a workflow it created has been approved; after that, edits and activations of that workflow apply without asking |

Under `first_publish` the agent still asks for a workflow it did not create (including one it only edits), for its
first publish even when a person already published the workflow by hand, and when someone else changed the draft after
the agent saved it. A draft test run of the agent always asks.

### Always asked: a change that widens what runs can use

Whatever `change_approval` says, a person decides when the version that would go live (with the workflows it runs as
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
