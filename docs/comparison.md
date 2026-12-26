# How Durable compares

Durable is a self-hosted platform for AI workflows and agents. It is built on [DBOS](https://docs.dbos.dev/architecture)
and it is not a general durable execution engine for your own code.

Pick the group you need first:

- **You want to write code that survives failures.** Look at [Temporal, Inngest, Restate, DBOS or LangGraph](#engines-and-frameworks-you-write-code-against). Durable does not replace them.
- **You want a platform where you define agents and workflows and then operate them.** Compare [Durable with Dify and n8n](#platforms-durable-dify-and-n8n).

Statements about other products come from their own documentation and licence texts. Every source was checked on
2026-12-13. "Not documented" means that we did not find it there. It does not mean that the product cannot do it.
Products change, so follow the links before you decide.

## Engines and frameworks you write code against

Checked on 2026-12-13.

| | Temporal | Inngest | Restate | DBOS | LangGraph |
| --- | --- | --- | --- | --- | --- |
| **What you write** | Workflow and activity [code](https://docs.temporal.io/workflows) | Functions made of [steps](https://www.inngest.com/docs-markdown/durable-execution/primitives/step-run) | [Services](https://docs.restate.dev/foundations/key-concepts) with an SDK | Functions marked as [workflows and steps](https://docs.dbos.dev/architecture) | [Graphs](https://docs.langchain.com/oss/python/langgraph/overview) or [functions](https://docs.langchain.com/oss/python/langgraph/functional-api) |
| **Where state lives** | A [database](https://docs.temporal.io/temporal-service/persistence): Cassandra, MySQL or PostgreSQL | [SQLite and an in-memory Redis](https://www.inngest.com/docs-markdown/self-hosting) by default; PostgreSQL and Redis can be configured | The server's own [log and local store](https://docs.restate.dev/references/architecture), with snapshots in object storage for clusters | [Postgres](https://docs.dbos.dev/architecture) | A [checkpointer](https://docs.langchain.com/oss/python/langgraph/checkpointers) you choose; [Agent Server](https://docs.langchain.com/langsmith/agent-server) uses PostgreSQL |
| **What you operate when self-hosting** | The [Temporal Server](https://docs.temporal.io/temporal-service/temporal-server) services, the database and your workers | One [server binary](https://www.inngest.com/docs-markdown/self-hosting) and your application | One [server binary](https://docs.restate.dev/server/overview) with a persistent volume, and your services | Your application and Postgres; [Conductor](https://docs.dbos.dev/conductor/self-hosting/hosting-conductor) is optional | Your application and a database, or an [Agent Server](https://docs.langchain.com/langsmith/deploy-standalone-server) with PostgreSQL, Redis and a licence key |
| **Licence** | [MIT](https://github.com/temporalio/temporal/blob/main/LICENSE) | [SSPL, with delayed Apache 2.0 publication](https://github.com/inngest/inngest/blob/main/LICENSE.md) | [Business Source License 1.1](https://github.com/restatedev/restate/blob/main/LICENSE) | Library [MIT](https://github.com/dbos-inc/dbos-transact-py/blob/main/LICENSE); self-hosted Conductor [proprietary](https://docs.dbos.dev/conductor/self-hosting/hosting-conductor) | Library [MIT](https://github.com/langchain-ai/langgraph/blob/main/LICENSE); Agent Server needs a [LangSmith licence](https://docs.langchain.com/langsmith/deploy-standalone-server) |
| **A step when the process dies** | Completed activities are [not run again](https://docs.temporal.io/activity-definition); one that never reports back is retried | Completed step results are [reused](https://www.inngest.com/docs-markdown/durable-execution/guides-and-advanced/error-handling/retries); the failed step is retried | The journal is replayed and completed steps are [skipped](https://docs.restate.dev/foundations/key-concepts) | Resumes from the [last completed step](https://docs.dbos.dev/production/workflow-recovery) | Resumes from a [checkpoint](https://docs.langchain.com/oss/python/langgraph/functional-api); an unfinished task may run again |
| **A non-idempotent outside call** | Make it idempotent; retries are [unlimited by default](https://docs.temporal.io/encyclopedia/retry-policies) and can be set to one attempt | A failed attempt [may have changed](https://www.inngest.com/docs-markdown/durable-execution/primitives/step-run) the other system: use an idempotency key | Failures are [retried by default](https://docs.restate.dev/guides/error-handling); send an [idempotency key](https://docs.restate.dev/develop/ts/journaling-results) | Steps run [at least once](https://docs.dbos.dev/python/tutorials/workflow-tutorial); automatic retries are [opt-in](https://docs.dbos.dev/python/tutorials/step-tutorial) | [Use idempotency keys](https://docs.langchain.com/oss/python/langgraph/functional-api) or check before writing |
| **Human approval** | Your code waits for [Signals or Updates](https://docs.temporal.io/encyclopedia/workflow-message-passing) | [`step.waitForEvent`](https://www.inngest.com/docs-markdown/durable-execution/durable-agents/human-in-the-loop) | [Signals and awakeables](https://docs.restate.dev/develop/ts/external-events) | Your code waits for a [message](https://docs.dbos.dev/python/tutorials/workflow-communication) | [`interrupt()`](https://docs.langchain.com/oss/python/langgraph/interrupts); the node starts again from its beginning |
| **Evals** | Not documented | [Scores recorded against runs](https://www.inngest.com/docs-markdown/agent-evals/overview) | A [pattern in your code](https://docs.restate.dev/ai/patterns/workflow-evaluator); nothing built in documented | Not documented | [LangSmith Evaluation](https://docs.langchain.com/langsmith/evaluation), a separate product |
| **Knowledge bases** | Not documented | Not documented | Not documented | Not documented | Not built in; you [assemble one](https://docs.langchain.com/oss/python/langchain/retrieval) with LangChain |

LangGraph is the library. LangChain's hosting product for it is
[LangSmith Deployment](https://docs.langchain.com/langsmith/deployment), and its runtime is the Agent Server. Running its
control plane in your own cluster [requires the Enterprise plan](https://docs.langchain.com/langsmith/deployment).

### When Temporal is the better choice

- Your workflows are your own code and you need loops, libraries and data structures of a programming language.
- Your services are written in [several languages](https://docs.temporal.io/workflows) and share one orchestration service.
- Workflows [run for years](https://docs.temporal.io/workflows). A Durable workflow run has a [deadline](workflows/deadlines.md#the-runs-deadline).
- You need a service that [scales its parts separately](https://docs.temporal.io/temporal-service/temporal-server) and you can operate it.

### When Inngest is the better choice

- You already have an application and want durable background functions inside it, triggered by events.
- You want [retries per step](https://www.inngest.com/docs-markdown/durable-execution/guides-and-advanced/error-handling/retries) and [flow control](https://www.inngest.com/docs-markdown/self-hosting) such as concurrency limits and throttling.
- Check the [licence](https://github.com/inngest/inngest/blob/main/LICENSE.md) against how you plan to offer your product.

### When Restate is the better choice

- You build services that call each other and need durable calls, timers and state between them.
- You want [one server binary](https://docs.restate.dev/server/overview) that keeps its own state, with no separate database.
- Your handlers run on [serverless platforms](https://docs.restate.dev/foundations/key-concepts), and Restate can [suspend them](https://docs.restate.dev/develop/ts/external-events) while they wait.
- Check the [additional use grant](https://github.com/restatedev/restate/blob/main/LICENSE) if you plan to offer a platform to others.

### When DBOS is the better choice

- You want durable execution for your own code and you already run Postgres. There is [no separate server](https://docs.dbos.dev/architecture).
- You do not need agents, a web console for definitions, knowledge bases or approval cards as a ready product.
- Durable itself uses the DBOS library. If the library is all you need, use it directly.

### When LangGraph is the better choice

- You need [explicit control](https://docs.langchain.com/oss/python/langgraph/overview) over an agent's graph, state and control flow in code.
- Your team already uses LangChain integrations and LangSmith.
- You want to [step back to an earlier checkpoint](https://docs.langchain.com/oss/python/langgraph/use-time-travel) and branch from it.

## Platforms: Durable, Dify and n8n

In all three you build a workflow from steps or nodes. The statements about Durable are taken from its code and tests.
The statements about Dify and n8n were checked on 2026-12-13.

| | Durable | Dify | n8n |
| --- | --- | --- | --- |
| **What you write** | [Declarative data](workflows/authoring.md): typed steps, edited in Studio or drafted by the [Architect](architect.md) | Nodes on a [visual canvas](https://docs.dify.ai/en/self-host/use-dify/build/workflow-chatflow), with [code nodes](https://docs.dify.ai/en/self-host/use-dify/nodes/code) | Nodes on a canvas, with a [Code node](https://docs.n8n.io/build/code-in-n8n/using-the-code-node) |
| **Where state lives** | [Postgres](concepts/architecture.md); uploaded files in a directory or S3-compatible storage | [PostgreSQL by default](https://docs.dify.ai/en/self-host/deploy/configuration/environments), with Redis and a vector store | SQLite at first; [PostgreSQL recommended](https://docs.n8n.io/deploy/host-n8n/install-options/production-requirements) for production |
| **What you operate when self-hosting** | API, worker, Studio and Postgres | A [Docker Compose stack](https://docs.dify.ai/en/self-host/deploy/quick-start/docker-compose): application services, database, Redis, vector store, code sandbox | n8n and its database; [queue mode](https://docs.n8n.io/deploy/host-n8n/configure-n8n/scaling/enable-queue-mode) adds Redis and workers |
| **Licence** | [Apache 2.0](https://github.com/juice91/durable/blob/main/LICENSE) | [Modified Apache 2.0](https://github.com/langgenius/dify/blob/main/LICENSE): a commercial licence for multi-tenant use or to remove its logo | [Sustainable Use License](https://github.com/n8n-io/n8n/blob/master/LICENSE.md); enterprise files need an Enterprise licence |
| **A step when the process dies** | Recorded steps are [not run again](concepts/durable-execution.md); the step in progress is run again, unless it is a write below | Not documented | The execution is [marked crashed](https://docs.n8n.io/deploy/host-n8n/keep-n8n-running/trace-executions-with-opentelemetry/span-reference); stalled queue jobs are [not retried automatically](https://docs.n8n.io/changelog/v20-breaking-changes) |
| **A non-idempotent outside call** | HTTP and MCP writes are [not repeated blindly](concepts/durable-execution.md#calls-with-side-effects-reserve-call-complete): after a crash without a saved result, or a [lost answer](concepts/durable-execution.md#timeouts-and-dropped-connections), the run ends `needs_attention` | The HTTP node [retries by default](https://docs.dify.ai/en/self-host/use-dify/nodes/http-request); the docs say to turn that off for writes | Not documented |
| **Human approval** | [Approval and input steps](guides/approvals.md), and approval before chosen agent tools | [Human Input node](https://docs.dify.ai/en/self-host/use-dify/nodes/human-input) | [Wait node](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.wait), and [approval before chosen AI tools](https://docs.n8n.io/build/integrate-ai/ai-examples/human-in-the-loop-for-tools) |
| **Evals** | [Test suites with scorers](guides/agents.md#check-quality) for agents and workflows | Not documented for self-hosting; Dify Cloud documents [retrieval evaluations](https://docs.dify.ai/en/cloud/use-dify/knowledge-base/test-and-tune) | [Evaluations](https://docs.n8n.io/build/integrate-ai/test-and-improve-ai-workflows/understand-why-to-test) |
| **Knowledge bases** | [Built in](guides/knowledge-bases.md), on pgvector | [Built in](https://docs.dify.ai/en/self-host/use-dify/knowledge/readme) | [Vector store nodes](https://docs.n8n.io/build/integrate-ai/understand-ai-components/retrieve-relevant-context) |

### When Dify is the better choice

- You want to build AI apps and chat experiences on a [visual canvas](https://docs.dify.ai/en/self-host/use-dify/build/workflow-chatflow) and publish them to end users.
- A workflow needs your own [Python or JavaScript](https://docs.dify.ai/en/self-host/use-dify/nodes/code) in the middle. Durable workflows cannot run it.
- You want to choose among [several vector stores](https://docs.dify.ai/en/self-host/deploy/configuration/environments). Durable uses pgvector.
- You want a hosted service. Dify has one; Durable does not.

### When n8n is the better choice

- Most of the work is connecting business applications. n8n has a large library of [ready-made integrations](https://n8n.io/integrations/).
- You want to drop [code](https://docs.n8n.io/build/code-in-n8n/using-the-code-node) into a workflow.
- AI is one part of an automation and not the centre of it.
- Check the [Sustainable Use License](https://github.com/n8n-io/n8n/blob/master/LICENSE.md): it limits use to your own business, non-commercial or personal purposes.

## Durable's limits

Durable makes a few trade-offs on purpose. Each item says what you give up and what you get for it. Check them
against your case before you build on it.

- **One Postgres server.** In the default install it holds the queue, the events, the workflow state and the vectors.
  You run, back up and restore one database, with no broker or second store to keep in step. It is also the one thing
  everything depends on: size it, back it up and watch it as such.
- **A lower throughput ceiling.** A queue in Postgres tops out earlier than a dedicated broker or log. Durable is built
  for runs that wait on models, tools and people, where a step takes seconds, not microseconds. For a high-volume
  event stream, keep the stream in your broker and start a run only for the events that need one.
- **Workflows are data, not code.** A workflow is a [versioned JSON definition](concepts/architecture.md#definitions-are-versioned),
  checked before it can be published. That is why the Architect can draft one, Studio can show every step, a run
  always knows which version it runs, and an earlier version can be restored. Your own code runs as a service behind
  [`http.request`](tools/http-request.md) or an [MCP server](mcp-servers.md), where you deploy, test and scale it on
  its own.
- **Every run has a deadline.** By default it is 14 days plus the longest single wait the workflow can make, so a
  forgotten run does not live forever. A workflow sets its own with `limits.max_run_duration` (up to 365 days), and
  `EAP_WORKFLOW_MAX_RUN_SECONDS` changes the default. See [the run's deadline](workflows/deadlines.md#the-runs-deadline).
- **The core will not change rapidly.** Durable's users run very different use cases, so the core takes in only what many of
  them need. It stays small on purpose: it builds no engine of its own, but runs on DBOS, Postgres with pgvector,
  Pydantic AI, ZITADEL and OpenFGA, all open source, with Durable's own code (Apache 2.0) as the glue. A need of one
  use case, such as a connector to one in-house system, rarely lands in the core soon. Build it at the edge instead,
  as an [MCP server](mcp-servers.md), a service behind [`http.request`](tools/http-request.md) or a
  [connection](connections.md), and use it without waiting for a release.
