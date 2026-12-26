# Agents

An agent is a model plus instructions, tools, knowledge and memory, saved as a versioned specification. Use an agent
when the model should decide what to do next. When the steps are known in advance, use a [workflow](workflows.md) that
calls the agent in one of them.

## The specification

| Part | Field | What it sets |
| --- | --- | --- |
| Name and model | `name`, `model`, `model_settings` | Which model answers, as `provider` and `name` |
| Instructions | `instructions` | The system prompt |
| Tools | `tools`, `mcp_tools` | [Platform tools](../tools/index.md) and tools of registered [MCP servers](../mcp-servers.md) |
| Secrets | `secrets` | Names of stored secrets the agent passes to tools; publishing grants them ([declaring secrets](../secrets.md#declaring-the-secrets-an-agent-uses)) |
| Other agents | `agent_tools` | Published agents the model may call ([agents as tools](../agents/agent-tools.md)) |
| Workflows | `workflow_tools` | Published workflows the model may call ([workflows as tools](../agents/workflow-tools.md)) |
| Approvals | `approvals` | Tools that need a person's decision before each call ([Approvals](approvals.md)) |
| Workflow management | `tools: ["workflows.manage"]`, `supervision` | The agent drafts, publishes, schedules and runs workflows, and when a person is asked ([Supervision](../agents/supervision.md)) |
| Operations as cards | `tools: ["operations.propose"]`, `operations` | The agent proposes a change a person would make in Studio; a person approves it on a card ([Operations as cards](../agents/operations.md)) |
| Bot | `bot` | Marks the agent as a [Bot](#bots), with an optional template id, icon and summary |
| Request context | `context_fields` | Typed values a caller supplies with each run |
| Page context | `accept_client_context` | Off by default. On: AG-UI `context` entries that name no context field reach the model with the turn ([page context](#context-from-a-web-page)) |
| Processors | `input_processors`, `output_processors`, `step_processors`, `stream_processors` | Guardrails such as `pii_redact`, `regex_blocklist`, `max_length` and `moderation` |
| Knowledge | `knowledge_bases` | Up to 8 [knowledge bases](knowledge-bases.md) the agent can search |
| Memory | `memory` | Working memory, observational memory and semantic recall |
| Output | `output` | A JSON Schema the answer must follow |
| Limits | `limits`, `fallback_models` | Caps per run (requests, tool calls, tokens, cost) and up to 3 fallback models |

## Models and tools

Not every model calls tools. One that does not still answers, so nothing fails: its runs hold model messages and never a
tool call, and the agent says it cannot do its job. Whether a model calls tools is `true`, `false` or unknown, from the
first of:

1. `EAP_TOOL_CALLING_MODELS` ([configuration](../configuration.md)): your declaration of the models of your gateway that
   call tools (`provider:name` or `provider:*`, comma separated). It makes them `true`, even against the provider's own
   answer;
2. the provider's report: `supports_function_calling` in a LiteLLM gateway's `GET /model/info`, `function_calling` in
   Cloudflare's model catalogue;
3. what the platform knows for certain: Anthropic's Claude 3, 4 and 5 families, and the scripted `test:*` models;
4. otherwise unknown.

`GET /api/v1/models` gives it as `function_calling` (`true`, `false` or `null`) on every item, and Studio's model picker
marks an agent's model "no tools" or "tools unknown".

An agent uses tools when its specification has any of: `tools` (including `workflows.manage`), `mcp_tools`,
`agent_tools`, `workflow_tools`, `knowledge_bases`, writable working memory, or structured `output` in `tool` mode (the
default). Publishing or restoring such an agent (Studio, the API, the Architect, the MCP tool `agent.publish`) checks
its model and each fallback model, and answers with a warning, never a refusal:

| Warning | Meaning | What to do |
| --- | --- | --- |
| `model_cannot_call_tools` | The model does not call tools | Choose another model |
| `model_tool_calling_unknown` | Nothing says whether it does | If it does, add it to `EAP_TOOL_CALLING_MODELS` |

Both the API and the worker read the setting, so set it on both.

## Models and PDFs

Every agent can read an attached PDF. A model whose PDF input is known (Claude on the `anthropic` provider, or a model
you declare in `EAP_PDF_INPUT_MODELS`) is sent the file; any other model is sent the text the server extracts from it,
without OCR. What a LiteLLM gateway reports does not count: see
[Attachments and feedback](../ag-ui.md#attachments-and-feedback).

## Models and images

A chat model is sent an attached image only when its image input is **known**. The first that answers wins:

1. You declare it in `EAP_IMAGE_INPUT_MODELS` (`provider:name` or `provider:*`, comma separated; set it on the API).
2. The platform knows the family: Claude on the `anthropic` provider, the vision models of the `openai` provider, the
   scripted test models.
3. A **probe** found that it sees images.
4. Otherwise it is unknown, and an image for it is refused before the run starts: 422
   `attachment_unsupported_by_model`, naming the model and how to enable it.

What a LiteLLM gateway reports (`supports_vision`) or a provider's catalogue says is its own configuration and is not
trusted. `GET /api/v1/models` shows the answer as `capabilities.image` with `capabilities.source` (`declared`,
`static`, `probe` with `probed_at`, `gateway` for an embedding model, `unknown`). `EAP_VISION_MODELS` is a different
list: it says which models may be shown [knowledge base images](../knowledge/images.md).

### The probe

A probe sends a model two small solid-colour pictures, made by the platform, one request each, and asks for the colour
in one word. Only two right answers count as image input. Each model's row keeps the time and one outcome:

| Outcome | Meaning | Takes images |
| --- | --- | --- |
| `ok` | Both colours named | Yes |
| `wrong` | An answer did not name the colour | No |
| `refused` | The image request was rejected (HTTP 400, 413, 415 or 422) and a text request was answered | No |
| `error` | No usable answer: another status, a time-out, an unreadable answer, text rejected too | Unchanged |

The rows hold no tenant data, no response body and no credential.

The API probes by itself, one minute after it starts and then hourly: every offered chat model (`EAP_ALLOWED_MODELS`,
with discovered names) on the `litellm`, `openai` and `cloudflare` providers that is neither declared nor a known
family, when it was never probed or last probed more than `EAP_MODEL_PROBE_MAX_AGE_DAYS` (default 30) ago; after an
`error`, a day later. Four models at a time, and one process per model. No request waits for a probe. `off` stops
these runs. Until a model's first probe has answered, its images are refused: declare it to skip the wait. The probes
call your providers with the platform's own keys; their tokens are not counted in any tenant's usage.

To probe now, run the command where the API runs (the same environment):

```sh
python -m eap_api.probe_models                            # every model that is due
python -m eap_api.probe_models --force                    # every model, whatever its age
python -m eap_api.probe_models --model litellm:my-model   # these models, now
```

It prints one line a model and exits 1 when a probe ended in an `error` or a named model was not probed, 2 for a model
that cannot be probed.

## Agents that manage workflows

An agent with the `workflows.manage` tool can write workflows, publish them and schedule them. Drafts are free;
publishing and activating wait for a person, according to the agent's `supervision` settings. A [Bot](#bots) supervises
routines this way: see [Supervision](../agents/supervision.md). When a routine fails it reads whose problem that is, reports
model, external service and platform failures, and
[hands a problem in the definition to the Architect](../agents/supervision.md#handing-a-problem-to-the-architect).

## Bots

An agent whose specification has a `bot` section is a Bot. The section's presence is the mark, so `{}` counts; every
field is optional:

| Field | Values |
| --- | --- |
| `template_id` | The template it was made from: at most 64 of `a-z`, `0-9` and `-` |
| `icon` | At most 8 characters as a reader counts them (grapheme clusters), such as one emoji, and 128 code points |
| `summary` | At most 200 characters |

Blank values are left out, and `icon` and `summary` are trimmed. The section grants nothing: tools, workflow management
and supervision are set by their own fields, and creating, editing and publishing a Bot follow the same rights, `If-Match`
and grant rules as any agent. An agent without the section keeps its exact stored JSON and `spec_hash`.

`GET /api/v1/agents?kind=bot` lists the Bots the caller may see (`archived=true` for the archived ones). What counts is
the specification that runs: the newest published version's, or the draft's while the agent has no version. Marking or
unmarking a published agent takes effect when the draft is published.

In the list and in `GET /api/v1/agents/{id}`:

| Field | Value |
| --- | --- |
| `bot` | The section of the specification that runs; `null` for an agent that is no Bot |
| `latest_version` | `null` for a Bot that was never published |
| `latest_spec_summary.model` | The published model |
| `latest_spec_summary.bot` | Bots only: the published section |
| `latest_spec_summary.supervision` | Bots only: the published [supervision settings](../agents/supervision.md#settings), defaults filled in |
| `latest_spec_summary.capabilities` | Bots only: the published `tools` (built-in tool ids, such as `workflows.manage`) |

## In Studio

Open **Agents**, then **New agent**, or describe what you want in the [Architect](../architect.md) and review the draft
it writes. The editor walks through the parts above; the **Bot** toggle is on its **Identity and model** step, and
the list's **Bots only** filter shows the Bots. The **Scorers** step, after **Tools**, attaches reusable scorers to the saved agent and suggests rules; unlike the other steps it
is not part of the draft: a change applies at once and is not part of a publish (a new agent is asked to save first). **Test draft** opens a chat on the unpublished draft. While the draft is not published, the agent page says so under
its header on every tab, and **Publish vN** there creates the version after a confirmation. A workflow that runs
draft agents can [publish them with it](../workflows/authoring.md#publishing-with-draft-agents).

## Through the API

Set `API` to your installation (the Compose quick start serves the API at `http://localhost:3000`) and `TOKEN` to a
credential it accepts ([Identity and access](../iam.md)).

```sh
# 1. Create a draft. Only name and model are required.
curl -X POST "$API/api/v1/agents" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{
  "spec": {
    "name": "Support triage",
    "instructions": "Classify the message as billing, bug or other, and say why in one sentence.",
    "model": {"provider": "openai", "name": "<a model your key can use>"}
  }
}'

# 2. Publish the draft as a version (AGENT_ID is the id from the answer).
curl -X POST "$API/api/v1/agents/$AGENT_ID/versions" -H "Authorization: Bearer $TOKEN"

# 3. Start a run. You choose run_id (a version 4 UUID); sending the same body again returns the same run.
RUN_ID=$(uuidgen | tr 'A-Z' 'a-z')
curl -X POST "$API/api/v1/agents/$AGENT_ID/runs" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d "{\"run_id\": \"$RUN_ID\", \"input\": \"I was charged twice\", \"version\": null}"

# 4. Stream its events (server-sent events).
curl -N "$API/api/v1/runs/$RUN_ID/stream" -H "Authorization: Bearer $TOKEN"
```

A model must be in `EAP_ALLOWED_MODELS` before an agent that uses it can be published
([Model providers](model-providers.md)). Conversations (multi-turn chat) start at
`POST /api/v1/agents/{agent_id}/conversations`.

## Context from a web page

A frontend that talks [AG-UI](../ag-ui.md) (CopilotKit, `@ag-ui/client`) sends `context`: pairs of a description and a
value, such as CopilotKit readables.

- A pair whose description is the name of a context field fills that field, with the same checks as the native
  `request_context`. Declare a field for each value the agent depends on.
- With `accept_client_context` on (the editor's **Request context** step, **Accept page context**), the other pairs
  reach the model in that turn's user message, marked as page-provided reference data. They are never part of the
  instructions, are kept only for that turn (at most 8 KiB), and pass the agent's input processors like the message
  does. Values that fill context fields are typed values and are not run through processors.

The rules, errors and an example are in [AG-UI, page context](../ag-ui.md#page-context-context).

## Memory

- **Working memory** is a small note, free text or a JSON schema, that the agent reads and updates.
- **Observational memory** condenses long conversations into notes.
- **Semantic recall** looks up related earlier messages by meaning; it needs an embedding model.

Memory can be read, edited, expired by retention settings and forgotten for one user through the API. The durable
engine's own record of past runs is covered by two further settings: [Workflow history](../configuration.md#workflow-history).

## Check quality

Test suites run cases against a published version with scorers: deterministic rules such as
[`regex`](../evals.md), or a model as judge. A workflow can have test suites too. Studio lists every suite on **Test
suites** and every run on **Test runs**. To compare versions, run a suite against each, then on the agent's Tests tab
open the suite, choose two runs as **Base** and **Target** under **Run history** and select **Compare**. Comparing runs
is for agent suites only.
