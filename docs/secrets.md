# Secrets

A secret is a credential the platform stores for a tenant: a name and an encrypted value. Agents, workflows, MCP
servers, source connections, webhook triggers and OAuth clients refer to it as `secret:<name>`; the value is resolved
at the moment of use and never shown again. A name is lowercase letters, digits, `_`, `.` and `-`, starts with a
letter and is at most 64 characters.

To call an outside service with a key, set up a [connection](connections.md): you type the key there, or choose a
stored secret, and steps and agents name the connection. A connection's secret stays an ordinary secret. It may still
be used as `secret:<name>`, and any stored secret except an OAuth client's may be chosen for a connection.

## Storing a secret

In Studio, **Settings → Secrets**: **Add secret** takes the name and a masked value, and never replaces an existing secret. To change a value, use **Replace
value** on the secret's row; its tags and access stay, whereas deleting the secret also removes the access given to
agents and workflows. An agent can ask for one with the
`secrets.request` tool: the person types the value into the masked field of the approval card. Over the API:

| Call | What it does |
|---|---|
| `PUT /api/v1/secrets/{name}` `{"value": "...", "tags": [...], "create_only": false}` | Create or replace the value. `tags` left out are kept. With `create_only: true` it only creates: a name that exists is `409 secret_name_taken` and nothing is written |
| `PUT /api/v1/secrets/{name}/tags` `{"tags": [...]}` | Replace the tags only |
| `GET /api/v1/secrets` | Names, tags and dates, never a value |
| `DELETE /api/v1/secrets/{name}` | Delete; refused while a managed MCP server, a webhook trigger or a connection uses it |

These routes take a signed-in person, not an API key. The value is encrypted with the platform key
(`EAP_SECRETS_KEY`, see [Configuration](configuration.md)).

## Tags

A secret has zero or more tags to find it by: a plain word (`rotate`) or `key:value` (`env:prod`, `team:data`).

- Lowercase letters, digits, `_`, `.` and `-`; each side of a `key:value` starts with a letter or digit.
- At most 64 characters a tag and 16 tags a secret. Repeats are dropped and the list is kept sorted.
- A tag is metadata: it is stored beside the name, readable by whoever may read the secret, and never derived from the
  value. Do not put a credential in a tag. A refusal (422 `secret_tag_invalid`) names the position of the bad tag, not
  its text.

Set tags when you create the secret (the Studio form and the approval card have an optional tags field), and edit them
later with **Edit tags**; that needs the permission to edit the secret and does not touch the value or restart
anything. `GET /api/v1/secrets?tag=env:prod` lists the secrets with that tag; repeat `tag` to require several.

Every change is written to the audit log as `secret.tags_change` with the secret's name and the tags added and
removed.

## Where a secret is used

`GET /api/v1/secrets/{name}/usages` answers:

```json
{
  "name": "crm-token",
  "unused": false,
  "incomplete": false,
  "usages": [
    {"kind": "workflow", "id": "…", "name": "Poster", "archived": false,
     "draft": false, "versions": [1, 2], "latest_version": 2, "via": []},
    {"kind": "mcp_server", "id": "…", "name": "tickets", "archived": false}
  ]
}
```

The same three fields are added to each secret by `GET /api/v1/secrets?usages=true`; `?unused=true` keeps only the
unused ones. Studio shows them as **Used by** on the Secrets page, with an **Unused only** filter.

| `kind` | What counts as a use |
|---|---|
| `agent`, `workflow` | `secret:<name>` in the draft or any published version, at any depth (nested steps, `http.request` headers, query, JSON and body). Names in an agent's `secrets` list count too. An agent's instructions and a definition's top-level description do not count. `draft` and `versions` say where |
| `agent`, `workflow` with `via` | The draft or latest version runs a published workflow (a `workflow` step, or an agent's workflow tool), at any depth, that refers to the secret |
| `mcp_server` | A managed server's environment variable, or a registered server's header |
| `connection` | A [connection](connections.md)'s credential reference |
| `webhook_trigger` | A trigger that verifies signatures with it |
| `oauth_client` | The client secret of a provider's OAuth client |

Everything is computed when asked, from the stored definitions. Three limits:

- A secret name that is only put together while a run executes cannot be seen.
- A grant that lets an agent or workflow use a secret ([Identity and access](iam.md)) is not a reference.
- Server headers are stored encrypted and are opened to read the names. If one cannot be opened (no platform key, or a
  key that no longer matches), `incomplete` is true and no secret is reported unused.

### Who sees what

Reading a secret's usages needs `read` on the secret. Each usage is listed only to a caller who may read that
resource: the agent or workflow (and, for a `via` entry, the workflow it goes through), the MCP server, the workflow of
a webhook trigger, the tenant (connections) or the permission to manage connections (OAuth clients).

`unused` is the one answer given for the whole tenant: it is false while anything that is not archived refers to the
secret, whether or not the caller may see it, so a cleanup does not delete a secret in use. It says nothing about what
that is. Archived agents, workflows and triggers are listed (`"archived": true`) but do not keep a secret in use;
restoring one brings its need for the secret back.

## Secrets used by an agent or workflow

`GET /api/v1/agents/{id}/secrets-used` and `GET /api/v1/workflows/{id}/secrets-used` list the secrets the draft and the
latest published version name, directly or through the workflows they run. Studio shows the list as **Secrets used** on
the workflow page and on the agent's Access tab.

Each entry says whether it is in the `draft`, in the `published` version (`latest_version`), and through which child
workflows (`via`). `exists` is false when no secret of that name is stored, and null when the caller may not read the
secret. A child workflow the caller may not read contributes nothing.

## Declaring the secrets an agent uses

A secret that a tool call gets at run time, because the instructions or the input say to pass it, is not written anywhere
in the specification as a `secret:<name>` reference. Name it in the agent's `secrets` list (names without `secret:`, at
most 32, unique; Studio: **Secrets** on the editor's Tools step):

```json
{"tools": ["http.request"], "secrets": ["feed-token"], "instructions": "Call the feed with secret:feed-token."}
```

The list declares what the agent uses. It is not a grant and it does not limit a run: publishing it grants the names, as
for any other reference ([Publish is the grant](iam.md)), and a call is allowed by the grant alone. Naming a secret only
in the instructions gives the agent no access.

Saving and reading a draft, the publish card and the Architect's save answer carry warnings. They never block, and they
hold names only:

| Code | When |
|---|---|
| `secret_only_in_instructions` | The instructions name `secret:<name>` and the agent neither declares it nor holds a grant for it. Only where grants are enforced |
| `secret_not_found` | A declared or referenced name is not stored. Nothing is granted for it: create it, then publish again |
| `secret_reserved` | The name is reserved for an OAuth client. It is never granted and never resolves in a run |

A release from before this field cannot read a specification that uses `secrets`. After a rollback such an agent does not
load or run until you roll forward again, or publish a version without the field. Agents that do not use it are
unaffected.

## A card that replaces a secret

A `secrets.request` card is raised when the Bot asks for a value. When the name already exists the card says so
("This replaces the existing secret 'x'") and its inbox item carries `secret: {name, replaces, used_by}`, where
`used_by` lists the agents, workflows, MCP servers and connections that refer to `secret:<name>`, by name, as the
approver may read them (never a value). The approval is bound to what the card said: when it said the name was new and
someone else stored a secret under it before the approval, the approval is refused (`409 secret_changed_since_card`),
the card is closed with a denial that tells the Bot why, and the new card says it replaces the secret. A client that
shows its own masked field reads `GET /secrets/{name}/usages` (404 `secret_not_found`: the name is free) before it
stores, and sends `create_only: true` when it showed "new".

## A Bot can propose a tag change or a delete

A Bot with the `operations.propose` tool can propose `secret.set_tags` (tier 1) or `secret.delete` (tier 3) as a card; the
person approves it, and a delete also needs them to type the secret's name. The card never shows a value, and the Bot can
never store one: a value enters only through the masked field of a `secrets.request` card or Studio's form. See
[Operations as cards](agents/operations.md).
