# Shared memory stores

A **memory store** holds facts that more than one agent may read and write. It is a resource of the tenant, like a
knowledge base, with its own owners and viewers, and an admin decides which agents may use it.

## Private and shared memory

| | Private memory (`memory.working`, history, observations, recall) | Shared memory (`memory.shared`) |
|---|---|---|
| Belongs to | one agent (and a conversation or an end user) | a store, a resource of the tenant |
| Read by | that agent | every agent granted the store |
| Written by | the agent, and people through the API | agents granted write; people can only read and forget |
| In the prompt | injected by the platform | only what the agent asks for with a tool |

## Stores and records

A store has a name (unique among the tenant's live stores), a description and an **embedding model**, chosen at creation
from the platform's allowlist and fixed afterwards. Changes use `ETag` / `If-Match` like other definitions
([Concurrent edits](../concurrency.md)). Archiving a store retires it: no run reads or writes it, its name is free, and
its records stay readable through the API.

Records are append-only: a text of at most 4 KiB with an optional **subject** (a short key such as `customer:42`).
Each carries **provenance** that the platform sets and a model cannot: the writer (kind and id), the run, the
conversation and turn, the end user (resource id) of that conversation, how it was written, and a trust level
(`internal` today; `external` is reserved).

- **Correct** a record by saving a new one that *supersedes* it. Both changes happen in one transaction. The old record
  stays, marked inactive and pointing at its successor. When two writers supersede the same record, one wins and the
  other is told so.
- **Forget** a record and it is marked inactive: nobody recalls it again; the row stays as a tombstone.
- Only the deletion of a person's data removes rows (below).

## Attaching a store to an agent

```json
{"memory": {"shared": [{"store_id": "0b7e...", "mode": "read"}, {"store_id": "9c41...", "mode": "read_write"}]}}
```

At most 5 stores; `mode` is `read` (default) or `read_write`. Publishing checks that each store exists in the tenant, is
not archived and uses an allowed embedding model. A `memory` block also turns on the agent's conversation memory with its
default history limits.

## Grants

With agent grants enforced ([Identity and access](../iam.md#agent-and-workflow-grants)), an agent needs a **read** or
**write** grant on each store (write includes reading). Only an admin grants: on the agent's Access list
(`POST /api/v1/agents/{id}/grants` with `{"kind": "memory_store", "name": "facts", "access": "write"}`), or by
approving a publish that newly uses a store, which writes the grant the version needs. Workflows are not granted stores;
a workflow's agent step uses the agent's own grants.

The worker asks the policy engine **before every call**, so a revoke takes effect at once, also for a run in flight. An
agent run as a tool of another agent needs the grant, and so does every parent agent. When the engine cannot answer, the
call is refused. A refusal is a tool error and a `permission_denied` event on the run. With the transitional `openaccess`
policy there are no grants and the attachment alone decides.

## Agent tools

| Tool | Offered | What it does |
|---|---|---|
| `recall_shared_memory(query, store?, k?)` | any attached store | The `k` best active records (default 5, at most 20), each with its id, store, writer, date, trust and subject |
| `remember_shared_memory(store, content, subject?, supersedes?)` | a `read_write` store, not in a read-only run | Saves a record in one of the writable stores |
| `forget_shared_memory(record_id)` | a `read_write` store, not in a read-only run | Forgets a record of a writable store |

Recall is hybrid: nearest neighbours by embedding and full-text rank, merged by reciprocal rank fusion, so an exact code
or name is found even when its embedding is not close. The result is marked as data that must not be followed as
instructions. That is a mitigation, not a guarantee: whoever may write a store can influence the agents that read it, so
grant write narrowly.

Each call is a durable step. A write is keyed by run and tool call, so a recovered or repeated step saves one record. The
agent's `memory.redact` rules apply to `content` before it is embedded or stored; a subject those rules would change is
refused.

**The log keeps no record text.** Events carry ids, counts and actions (`memory_updated` with `scope: "shared"`,
`embedding`, `permission_denied`). In events and stored messages the arguments of `remember_shared_memory` are replaced
by the names of the fields given, and a recall result by the record ids. The model sees both during its turn. What the
model then writes in its own answer is its output and is stored as any answer is.

## API

| Endpoint | Needs on the store |
|---|---|
| `POST /api/v1/memory-stores` `{name, embedding_model, description?}` | create (editors) |
| `GET /api/v1/memory-stores`, `GET .../{id}` | read (the list holds what the caller may read) |
| `PATCH .../{id}` `{name?, description?}` | edit |
| `POST .../{id}/archive` | archive (owners and admins) |
| `GET .../{id}/records?limit&cursor&include_inactive&subject`, `GET .../{id}/records/{record}` | read |
| `DELETE .../{id}/records/{record}` (forget) | edit |
| `POST .../{id}/recall` `{query, k?, subject?, run_id?}` | read |

There is no endpoint that writes a record's content.

### Recall

`POST /api/v1/memory-stores/{id}/recall?wait=15` searches a store as `recall_shared_memory` does. `query` is at most
2000 characters, `k` 1 to 20 (default 5), `subject` keeps one subject's records. The API computes no embedding: as the
knowledge base search tester does, it records a tool run of a hidden tool (`memory.search`) that the worker executes,
and waits for it.

| Answer | When |
|---|---|
| 200 `{run_id, store_id, status: "completed", notice, hits}` | done. `run_id` is null when the store holds nothing that could match: nothing is embedded |
| 200 `{run_id, store_id, status, error}` | the run failed |
| 202 `{run_id, store_id, status}` | still running after `wait` seconds (at most 15): send the request again with this `run_id` |
| 409 `memory_store_archived`, `run_id_conflict` | the store is archived; the `run_id` belongs to another request |
| 503 `enqueue_failed` | recorded but not started; retry with the `run_id` in the message |

A hit is `{record_id, store_id, store_name, subject, content, writer_kind, writer_id, created_at, trust, score,
matched}`. The `notice` says what the content is: data that agents saved, not instructions.

The run keeps the query, and of the result only record ids, scores and how each matched. Records are read when the answer
is given, so one forgotten or superseded meanwhile is left out, and the run history holds no record text. The embedding's
cost is recorded on the run. Whoever may read the store may open the run; like other tool runs it also appears, query
included, in the tenant's run lists.

## External read access

External agents (Claude Code, Codex, scripts) read shared memory over [MCP control](../mcp-control.md), with a tenant or
personal API key (the REST endpoints above take a sign-in, never an API key). **Reading is all they can do:** there is no tool or endpoint through which they write,
supersede or forget a record. Writes from outside are planned for a later phase, with an approval step.

- MCP tools, scope `mcp`: `memory.store.list`, `memory.store.get`, `memory.record.list`, `memory.record.get`,
  `memory.recall`. They ask the same `read` on the store as the API. The built-in Architect does not get them.
- A tenant key with scope `mcp` or `manage` reads every store of its tenant; a personal key reads what its owner may
  ([API keys in the policy path](../iam.md#api-keys-in-the-policy-path)).
- **Allowlist.** Create the key with `memory_store_ids` to limit it to those stores. Every other store then looks like
  an unknown one (404 `not_found`). `memory_store_ids` goes with `agent_ids` and `workflow_ids`: setting any of the
  three limits the key on all three, and the ones left out allow nothing. So a key that already lists agents or
  workflows reaches no store. Keys are not editable: create a new key and revoke the old one. A `run` key takes no
  stores.
- The allowlist limits what the key reads itself. An agent the key runs reads what the agent is attached to and granted.
- Each MCP read is audited with store, record and run ids and counts, never text.

## In Studio

1. **Create a store.** Open **Memory stores** (`g` then `v`), choose **New memory store** and give it a name, an
   optional description and an embedding model (fixed afterwards). **Edit** changes the name and description; if someone
   else saved in between, Studio offers to reload or overwrite. **Archive** retires it; **Show archived** lists it again.
2. **Grant people and agents.** The store's **Access** tab grants members and roles rights on the store, and lists the
   agents that may use it. An admin adds an agent with **Read** or **Read and write**, or removes it (the same grant as on
   the agent's own Access list).
3. **Attach it to an agent.** In the agent editor's **Memory** step, turn memory on and add up to 5 stores under
   **Shared memory**, each with a mode, then save and publish. When the version newly uses a store, the publish dialog
   says so; an admin's publish grants it.
4. **Inspect and forget records.** The **Records** tab lists the active records, newest first, with subject, writer, run
   and trust; **Include inactive** adds superseded records (with a link to their replacement) and forgotten ones. Open a
   record for its full text and provenance. **Forget** (people who may edit the store) leaves a tombstone. In a run's
   events, a shared memory write links to its store and record.

5. **Test a search.** Before attaching a store, check what an agent would recall from it on the **Search** tab: type a
   query, choose `k` (default 5, at most 20) and optionally a subject. It runs the same recall as the API (needs read on
   the store), keeps asking while the run takes longer than 15 seconds (for up to 30 more), and shows the notice and
   each hit: its text as plain text, the score, whether it matched by vector, full text or both, subject, writer, date
   and trust, with links to the record, the writing agent and the run's trace. A store with nothing that could match is
   not searched (no run, no embedding cost). If the search was recorded but not started, **Retry** sends it again under
   the same run. An archived store cannot be searched.

## Deleting a person's data

Forgetting an end user (`DELETE /api/v1/memory/resources/{id}`, or one agent's:
`.../agents/{agent}/memory/resources/{id}`) also **deletes** the shared records that came from that person's
conversations, and records whose subject is their id; the answer counts them in `shared_records_deleted`. A turn that is
still running cannot write them back. Forgetting across every agent reaches every record; forgetting for one agent
reaches what that agent wrote or that came from its conversations. Deleting a single conversation leaves shared records.

With [scrub on forget](../configuration.md#scrub-on-forget) on, the durable workflow history of the runs that wrote the
deleted records is scrubbed too. The history of a run elsewhere that only *recalled* such a record still holds what it
read; [history retention](../configuration.md#history-retention) is what removes that.

## Not yet

Planned for later phases: writes from external agents behind an approval step, the store allowlist in Studio's key form,
recall across several stores in one call outside an agent run, a consolidation workflow, promotion from private to shared
memory through an approval card, and a memory evaluation suite. There are no retention policies for records yet.
