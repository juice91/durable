# Connections

A connection is a named way to reach one outside service. You set it up once. After that a workflow step or an agent
calls the service by the connection's name, and never holds the key.

- **One place to set up.** A service is set up in **Settings → Connections**. There you type the key, or choose a
  secret that is already stored.
- **The secret stays ordinary.** A connection keeps the *name* of a secret, never its value. The secret is a normal
  [secret](secrets.md): a step or an agent may still use it as `secret:<name>`, and any stored secret may be chosen
  for a connection, except the client secret of an OAuth client.
- **Publishing is the grant.** Publishing a workflow or an agent that names a connection allows it to use that
  connection. Nobody approves each call. If you want a person's OK for a call, add an
  [`approval` step](architect-format.md#approval-and-input) before it in the workflow.

Creating, changing, testing, checking and deleting a connection needs the `manage_connections` right (an admin).
Everyone who can read the workspace can see the list.

## Set one up

In Studio, **Settings → Connections → Add connection**:

1. **Service.** **GitHub**, or **Custom service** for any other HTTP API. Knowledge-base
   [source providers](kb-sources.md) that are installed are listed too.
2. **Name.** Steps and agents use this name, for example `crm`.
3. **Base URL.** An `https` address, for example `https://api.example.com` or `https://api.example.com/v2`.
4. **Sign-in** and the credential (see the next section).
5. **Test.** It sends one request with what is in the form and stores nothing.
6. **Add connection.** A new key that you typed is stored as a secret first, then the connection is saved.

For a credential, choose **Use a stored secret**, or **New secret** and give it a name and a value. The value field is
masked and the value is never shown again. A new secret never replaces one that exists. A line break at the end of a
pasted key is removed.

If another connection already goes to the same service and host, the form says so. You can still save.

## Custom services

A custom service takes everything from the connection:

| Sign-in | What is sent | Secret |
|---|---|---|
| **API key or token** | The key in a header or in a query parameter | `token` |
| **User name and password** | An `Authorization: Basic …` header | `password` |
| **No sign-in** | Nothing | none |

For a key you also choose:

- **Where the key goes:** a header, or the address (a query parameter).
- **Header name** or **Parameter name.** The default header is `Authorization`.
- **Text before the key.** For the `Authorization` header the default is `Bearer ` (with the space). For any other
  header and for a query parameter it is empty. The form shows what will be sent.

**Test path** is a path that answers well when the key works, for example `/me`. Without one, Test asks for `/`.

The key is sent only to the connection's **allowed hosts**. By default that is the host of the base URL. To allow more
hosts, set `config.allowed_hosts` over the API; an entry is `host` or `host:port`:

```json
{"name": "crm", "service": "custom", "kind": "api_token", "base_url": "https://api.example.com",
 "config": {"auth": {"in": "header", "name": "X-API-Key"},
            "allowed_hosts": ["api.example.com", "files.example.com"],
            "test": {"method": "GET", "path": "/me"}},
 "credential_refs": {"token": "secret:crm-token"}}
```

That is the body of `POST /api/v1/settings/connections`. `credential_refs` takes secret names only, never a value.

A shipped service (GitHub) already knows its sign-in and its address. Its token is optional, for reading public
repositories. A self-hosted instance gets its own base URL; the allowed hosts can only be made fewer, not more.
For knowledge-base sync from GitHub see [the GitHub provider](providers/github.md).

## Use it in a workflow step

Give [`http.request`](tools/http-request.md) a `connection` and a `path`:

```json
{"id": "contacts", "type": "tool", "tool_id": "http.request",
 "input": {"method": "GET", "connection": "crm", "path": "/v1/contacts"}}
```

- `path` starts with `/` and is added after the base URL. It may be a `{"$template": …}`.
- Instead of `path` you can give a full `url`, but only on an allowed host. Give exactly one of the two.
- `connection` is a literal name. It cannot come from a `$ref` or a `$template`, so that publishing knows what the
  workflow uses.
- Do not set the header or the query parameter that the connection writes (`auth_conflict`).
- No approval card appears for the call.
- With [`max_redirects`](tools/http-request.md#redirects), a redirect to an allowed host keeps the key. A redirect to
  any other host drops it.
- The key is added right before the request is sent. The run's records keep the connection's name. If the service
  repeats the key in its answer, the result shows `[REDACTED]`, and so do later results of the same run.

An answer such as 401 is a normal result (`ok: false`), not an error. Route on it with a `branch` step.

## Use it in an agent

Give the agent the tool `http.request` and list the names in `connections` (at most 32). In Studio: the editor's
**Tools** step, **Connections**.

```json
{"tools": ["http.request"], "connections": ["crm"], "instructions": "Read contacts with connection crm, path /v1/contacts."}
```

The model sees the names of the agent's connections and nothing else about them, so say in the instructions what to
call. A connection that is not in the list is refused (`connection_not_granted`). If every `http.request` call of the
agent must wait for a person, add `"approvals": {"tools": ["http.request"]}`.

## Publishing and grants

Grants need a policy engine that keeps them, and runs are checked against them when `EAP_AGENT_GRANTS_ENFORCE` is on
(see [Identity and access](iam.md#agent-and-workflow-grants)). The default engine keeps no grants, and then only an
agent's own list limits which connections it calls.

With grants:

- Publishing a version that names a new connection shows a card: "This version newly uses connection `crm`. Approving
  grants them." Only a person with `manage_connections` can approve it.
- The grant is for the agent or the workflow, all its versions. It covers the connection's secrets for calls through
  the connection. It does **not** allow `secret:<name>` in a step or a call; that needs its own grant.
- A workflow that runs other workflows also needs their connections; the card lists them.
- Remove or add a grant under **Access** on the agent or workflow page. A change reaches the next run, not one that
  is already running.
- A name that does not exist when you publish is not granted. Publishing only warns. Create the connection, then
  publish again.
- A single tool run (not a workflow or an agent) may use a connection only when the person who starts it has
  `manage_connections`.

## Who uses it

**Settings → Connections** shows for each connection **Used by** and **Last used**, or **Unused**.

A user is a knowledge-base source on the connection, the latest version of an agent or workflow that is not archived,
and a version that a webhook trigger or an MCP or A2A export starts (also while it is disabled), with everything that
version runs. A draft does not count.

While something uses a connection you cannot **rename** or **delete** it (`connection_in_use`; the answer names the
users). You can disable it, or change its address or key. Deleting a connection also removes its grants. Its secrets
stay.

## Check, disable and change a key

- **Check** (in the row's menu) tries the saved connection and keeps the result in **Status**.
- **Disable** stops all use at once: the next call fails with `connection_disabled`, also in a run that is already
  running. **Enable** brings it back.
- **New key, same secret:** **Edit → Replace value**. Everything that uses that secret gets the new value from its
  next call. The form lists the other users.
- **Another secret:** **Edit**, choose it, **Save changes**. You can also type a new one there.
- The **service** and the **sign-in type** of a connection cannot be changed. Make a new connection for that.
- A secret cannot be deleted while a connection names it (`secret_in_use`). Take it out of the connection first.

## Error codes

A step that gets one of these fails the run with that code, unless the step has `on_error: continue`. An agent gets it
as the tool's result. Nothing is sent after a refusal.

### When a step or an agent calls

| Code | What happened | What to do |
|---|---|---|
| `connection_not_found` | No connection has this name. Publishing also warns with it | Add the connection, or correct the name |
| `connection_disabled` | The connection is disabled | **Enable** it |
| `connection_not_granted` | The agent does not list it, or this run has no grant for it | Add it to the agent's `connections`; publish again and let an admin approve |
| `connection_mode_unsupported` | The connection signs in in a way a call cannot use (it is for knowledge-base sync) | Make a connection with an API key, user name and password, or no sign-in |
| `connection_target_invalid` | `url` and `path` are both given or both missing, `path` has no `connection`, the path is not a plain path, or the connection's settings contradict each other | Correct the step's input, or the connection |
| `connection_host_refused` | The address is not `https` on an allowed host | Use `path`, or add the host to the allowed hosts |
| `auth_conflict` | The call sets the header or query parameter that the connection writes | Remove it from the call |
| `secret_not_found` | A secret of the connection is not stored | Store it, or choose another in the connection |
| `secret_unreadable` | The secret cannot be decrypted, or cannot be sent (it is empty, has a line break inside, has non-ASCII characters for a header, or ends with a space) | **Replace value** |

The call can also end with the codes of [`http.request`](tools/http-request.md) itself, such as `outbound_blocked`
(a private address), `http_timeout` or `http_connect_failed`.

### When you save, test or check

| Code | What happened | What to do |
|---|---|---|
| `connection_auth_failed` | The service answered 401 or 403 | Replace the key, or check the sign-in settings |
| `connection_test_failed` | The service answered with another status that is not success; a redirect counts too | Check the base URL and the test path |
| `connection_unreachable` | No answer | Check the address and that the service is up |
| `connection_host_refused` | The address is not allowed, for example on a private network, or the allowed hosts would be wider than a shipped service's | Use a public `https` address |
| `connection_target_invalid` | The base URL, hosts, test path or sign-in settings are not usable | Correct them |
| `connection_mode_unsupported` | This sign-in cannot be tested before it is saved, or a custom service cannot use it | Save it and use **Check** |
| `connection_disabled` | **Check** on a disabled connection | **Enable** it first |
| `connection_response_invalid` | A source provider got an answer it cannot read | Check the base URL; see [source failures](kb-sources.md) |
| `source_adapter_not_found` | No installed provider can check this connection | Install the provider package |
| `secret_missing` | A chosen secret is not stored | Store it, or choose another |
| `secret_unreadable` | The secret cannot be sent as it is | **Replace value** |
| `secret_name_taken` | A new secret has the name of one that exists | Choose the stored one, or another name |
| `secret_ref_required` | A value was given where a secret name belongs | Give `secret:<name>` |
| `secret_reserved` | The secret is the client secret of an OAuth client | Choose another secret |
| `connection_name_conflict` | A connection has this name | Choose another name |
| `invalid_request` | A field is missing or wrong; the message says which | Correct it |

### When you change, delete or grant

| Code | What happened | What to do |
|---|---|---|
| `connection_in_use` | You renamed or deleted a connection that something uses | Change or remove the users first |
| `connection_not_found` | The connection was deleted | Reload the list |
| `revision_mismatch` | Someone else changed it after you opened it | Reload, then save again |
| `secret_in_use` | You deleted a secret that a connection names | Choose another secret in the connection first |
| `grant_approval_required` | You cannot approve a publish that grants a connection | Ask an admin to approve it |
| `connection_service_mismatch` | A knowledge-base source was put on a connection of another service or sign-in type | Choose a connection of the source's provider |

## What it does not do yet

- A step or an agent cannot use OAuth tokens. OAuth client credentials work for knowledge-base sync only.
- No sign-in with a person's consent, and no log-in request that answers a token.
- MCP servers and `mcp_tool` steps do not use connections.
- GitHub is the only shipped service definition. Every other API is a custom service.
- A connection has no access list of its own: admins manage all of them.
- The form does not add allowed hosts; use the API.
- [`http.request_unsafe`](tools/http-request-unsafe.md) takes no connection.
