# Secrets

A secret is a credential the platform stores for a tenant: a name and an encrypted value. Agents, workflows, MCP
servers, source connections, webhook triggers and OAuth clients refer to it as `secret:<name>`; the value is resolved
at the moment of use and never shown again. A name is lowercase letters, digits, `_`, `.` and `-`, starts with a
letter and is at most 64 characters.

## Storing a secret

In Studio, **Settings → Secrets** takes the name and a masked value. An agent can ask for one with the
`secrets.request` tool: the person types the value into the masked field of the approval card. Over the API:

| Call | What it does |
|---|---|
| `PUT /api/v1/secrets/{name}` `{"value": "...", "tags": [...]}` | Create or replace the value. `tags` left out are kept |
| `PUT /api/v1/secrets/{name}/tags` `{"tags": [...]}` | Replace the tags only |
| `GET /api/v1/secrets` | Names, tags and dates, never a value |
| `DELETE /api/v1/secrets/{name}` | Delete; refused while a managed MCP server or a webhook trigger uses it |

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
| `agent`, `workflow` | `secret:<name>` in the draft or any published version, at any depth (nested steps, `http.request` headers, query, JSON and body). An agent's instructions and a definition's top-level description do not count. `draft` and `versions` say where |
| `agent`, `workflow` with `via` | The draft or latest version runs a published workflow (a `workflow` step, or an agent's workflow tool), at any depth, that refers to the secret |
| `mcp_server` | A managed server's environment variable, or a registered server's header |
| `connection` | A source connection's credential reference |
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
