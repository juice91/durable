# Connect ChatGPT and Claude

Connect ChatGPT, claude.ai or the Claude desktop app to your Durable workspace over OAuth, so you can ask about your
agents, workflows and runs from the chat and hand changes to the built-in Architect. Nobody types a Durable password or
API key into the chat product.

An operator prepares the platform once; after that each connection takes a few minutes. In the examples,
`durable.example.com` stands for the address of your own installation.

## Which way to connect

| You use | Connect with |
|---|---|
| A chat product that signs in with OAuth: ChatGPT, or a Claude custom connector on claude.ai and in the desktop app | OAuth: this guide |
| A coding agent or a script that takes a pasted key: Claude Code, Codex, `curl` | An API key: [Connect a client](../mcp-control.md#connect-a-client) |
| An external agent that only runs the workflows you export to it | A `run` key: [External agents](../external-access.md) |

## What a connection can do

A connection gets the `architect` scope, in the workspace of the person who approved it.

- **Read.** Every [read tool](../mcp-control.md#read-mcp-or-manage) and [resource](../mcp-control.md#resources): agents,
  workflows, runs with their inputs, outputs, events and logs, schedules, knowledge bases, shared memory, approvals,
  evaluations and webhooks, for the whole workspace. The one read it does not get is `settings.connection.check`.
- **Talk to the Architect.** `agent.chat` with the built-in [Architect](../architect.md), and with no other agent, in
  conversations this connection started. This is how it changes anything: it asks the Architect.
- **Start published workflows, after approval.** Ask it to run one: the Architect opens an approval card with the
  workflow, version and input, and the run starts once the card is approved. It reports the result.
- **Create or change schedules, after approval.** Ask for another time or input: the Architect opens an approval card
  that shows what the schedule had and what it gets, and the change is made once the card is approved.
- **Decide the approval cards of its Architect.** `approvals.decide`, for cards of the Architect's runs in this
  connection's conversations. Cards and input steps **inside a workflow it started** are decided by a person in Studio.

It cannot call any other tool that changes something, and its token works on the MCP endpoint only.

**Publishing can be approved from the chat.** The Architect saves drafts; publishing, archiving and schedule changes
arrive as approval cards. You can approve a card in Studio, or tell the chat product to approve it, and it does so with
`approvals.decide`. The chat product is instructed to read the card to you and ask first, but Durable cannot check that
it did. If you want to approve in Studio only, say so in the chat and keep the product's own confirmation for tool calls
switched on. In ChatGPT and Claude a card with **Approve**, **Deny** and **Open in Studio** can appear in the chat when
the Architect needs an approval, so you can read it and press a button there
([approval cards](../mcp-control.md#approval-cards)). Where no card appears, use the link or answer in words as before.
A publish that needs a new grant of an MCP server or a secret (under a policy engine that keeps
[grants](../iam.md)) cannot be approved by a connection: an admin approves it in Studio.

**Secrets.** No tool returns the value of a stored secret. Answers that carry what a run, a model or a person wrote are
masked: credential-looking values read `[REDACTED]`, and a masked value is refused if it is written back. Definitions
and configuration are returned as stored, with `secret:<name>` references. Masking goes by field name and by shape, so a
credential typed into free text may not be recognised: see [Masking](../mcp-control.md#masking).

What the read tools return is text that other people and systems wrote, and it goes to the chat product. Connect only
a product you are willing to show that data to.

## Before you start (operator, once)

You need:

- **A public HTTPS address** for Durable that the chat product's servers can reach from the internet
  ([Expose Studio and the API](../expose.md)).
- **Production sign-in** (`EAP_AUTH_MODE=production`) with the [built-in admin account](../admin-account.md) or ZITADEL.
  Registering clients and approving connections needs one of these two; a person signed in through Cloudflare Access
  alone cannot do either.

Set these on the API:

| Setting | Value |
|---|---|
| `EAP_MCP_OAUTH_ENABLED` | `true`. Off by default |
| `EAP_EXTERNAL_BASE_URL` | The public origin, for example `https://durable.example.com`. It must be `https` (`http` only for localhost) |
| `EAP_MCP_OAUTH_CLIENT_ADMINS` | Who may register clients: their subjects, separated by spaces. Each must also be an admin of their workspace. Unset: nobody |
| `EAP_STUDIO_URL` | Where people reach Studio. The sign-in page of a connection links here; unset, it uses `EAP_EXTERNAL_BASE_URL` |

A person's **subject** is shown in Studio under **Settings → Profile**, next to "Subject". It looks like
`localadmin:<username>` for the built-in admin, or `zitadel:<id>` with ZITADEL.

With the [Compose quick start](../quickstart-compose.md), `compose.yaml` does not pass these variables on from `.env`,
and its `EAP_STUDIO_URL` defaults to localhost. Create `compose.override.yaml` beside it:

```yaml
services:
  api:
    environment:
      EAP_MCP_OAUTH_ENABLED: "true"
      EAP_EXTERNAL_BASE_URL: https://durable.example.com
      EAP_STUDIO_URL: https://durable.example.com
      EAP_MCP_OAUTH_CLIENT_ADMINS: "localadmin:<username>"
```

Then run `docker compose up -d --wait`. On Kubernetes, set the same variables on the `api` Deployment or its ConfigMap.
The API refuses to start if OAuth is on without `EAP_AUTH_MODE=production` and `EAP_EXTERNAL_BASE_URL`.

**Proxy.** These paths must reach the API from the internet, without a sign-in gate or a bot challenge in front:

- `/api/v1/mcp` and `/api/v1/mcp-oauth/`
- `/.well-known/oauth-protected-resource/` and `/.well-known/oauth-authorization-server/`, at the **root** of the origin

If your proxy sends everything to Studio, Studio forwards all of them to the API (its container image does this). If
your proxy routes `/api/` straight to the API, route the two `/.well-known/` prefixes there as well.

**Check** both discovery documents from outside your network:

```sh
curl -s https://durable.example.com/.well-known/oauth-protected-resource/api/v1/mcp
curl -s https://durable.example.com/.well-known/oauth-authorization-server/api/v1/mcp-oauth
```

Both return JSON. The first names `https://durable.example.com/api/v1/mcp` as `resource`; the second names
`https://durable.example.com/api/v1/mcp-oauth` as `issuer`. An HTML page or a 404 means the path does not reach the
API, or OAuth is off.

Every setting, with its default and limits, is in [Configuration](../configuration.md).

## Register a client in Studio

Each chat product is registered once, as an **OAuth client**. Clients belong to the platform, not to one workspace, so
everybody on your installation connects ChatGPT through the same ChatGPT client. Durable has no dynamic client
registration (DCR) and does not read client ID metadata documents (CIMD): you register the client yourself and give the
product its ID.

Have the product's callback URL ready before you register: the sections for [ChatGPT](#chatgpt) and
[Claude](#claude-claudeai-and-the-desktop-app) say where it comes from. If it changes later, you
[edit the client](#edit-or-delete-a-client) and keep its ID.

1. Open **Settings → Platform → OAuth clients** and select **Register client**. The section is shown only to the
   people listed in `EAP_MCP_OAUTH_CLIENT_ADMINS`.
2. Fill in:

   | Field | Value |
   |---|---|
   | **Name** | For example `ChatGPT` or `Claude`. People see it when they approve a connection |
   | **Redirect URIs** | One per line, exactly as the product gives them (`https`) |
   | **Authentication** | **Public client (PKCE, no secret)**, the default |
   | **Scopes it may ask for** | `architect` only, the default |
   | **Allow http redirects to localhost (desktop clients)** | Leave off: neither ChatGPT nor Claude needs it |

3. Select **Register client**. The dialog shows the **Client id**; copy it. It stays visible in the client's row.

A public client has no secret. It proves itself with PKCE (`S256`), and its token endpoint authentication method is
`none`.

### Edit or delete a client

**Edit.** Open **Settings → Platform → OAuth clients** and select **Edit** on the client's row. You can change its name,
its redirect URIs (add, remove or change a line) and the scopes it may ask for, then select **Save**. The client ID and
the authentication method stay the same, so the chat product goes on using the ID it has. When a product shows a new
callback URL (ChatGPT does for each new connector), add it here.

- People already connected stay connected when redirect URIs change. A sign-in that is waiting on a removed URI ends:
  start it again.
- Removing a scope takes it from existing connections at their next request. They can still read: to stop that too,
  disable or delete the client. Adding a scope gives an existing connection nothing until it connects again.

**Disable** stops every connection of the client, in every workspace, at its next request. You can **Enable** it again.

**Delete** removes the client for good. The confirmation says how many active connections it ends. Confirming ends those
connections first, in every workspace, then removes the client: its ID stops working and cannot be restored. If you may
want the client back, disable it instead.

## ChatGPT

Use ChatGPT on the web. The labels below are quoted as they read today; ChatGPT changes them often, so yours may differ.
Custom servers may also need to be allowed by your ChatGPT plan or workspace administrator.

1. Start adding a custom MCP server: open [ChatGPT Plugins](https://chatgpt.com/plugins), select the plus button, then
   "Add custom MCP server". (Earlier layouts call this creating a connector or an app, under ChatGPT's settings.)
2. Enter a name, and as the server URL:

   ```text
   https://durable.example.com/api/v1/mcp
   ```

3. Choose "OAuth" as the authentication, and open the advanced OAuth settings.
4. Copy the **callback URL** that ChatGPT shows there. It looks like `https://chatgpt.com/connector/oauth/<id>`, or is
   `https://chatgpt.com/connector_platform_oauth_redirect`. Copy the one on your screen, not one from this page.
5. In Studio, [register the client](#register-a-client-in-studio) with that URL as its redirect URI, and copy the
   client ID. Leave the ChatGPT form open meanwhile.
6. Back in ChatGPT, fill in the OAuth settings:

   | Setting | Value |
   |---|---|
   | Client ID | The client ID from Studio |
   | Client secret | Leave empty |
   | Token endpoint auth method | `none` |
   | Scope | `architect` |

7. Accept the risk warning ("I understand and want to continue"), select "Create as a plugin", then install and connect
   it. A Durable page opens with a short code: [approve the connection](#approve-the-connection).
8. In a chat, select the plugin (type `@` and its name) and ask, for example, "list my Durable agents".

The ChatGPT **desktop app** has an "MCP" form of its own that asks for a token or an environment variable. That is not
this flow. Add the server in ChatGPT on the web, as above.

## Claude (claude.ai and the desktop app)

claude.ai and the desktop app share their connectors and use the same callback. The labels below are quoted as they read
today; Claude changes them often, so yours may differ.

1. In Studio, [register the client](#register-a-client-in-studio) with both of these redirect URIs, and copy the client
   ID:

   ```text
   https://claude.ai/api/mcp/auth_callback
   https://claude.com/api/mcp/auth_callback
   ```

2. In Claude, open your connectors ("Customize" → "Connectors"; earlier layouts: "Settings" → "Connectors"), select
   "Add", then "Add custom connector".
3. Enter a name, and as the server URL:

   ```text
   https://durable.example.com/api/v1/mcp
   ```

4. For the sign-in, choose OAuth, and for the OAuth client choose "Your own OAuth client" (in some layouts the fields
   are under "Advanced settings"). Enter the client ID and **leave the secret empty**. Claude's other choices register
   it automatically (DCR) or use its published identity (CIMD); Durable supports neither.
5. Add the connector, then select "Connect". A Durable page opens with a short code:
   [approve the connection](#approve-the-connection).

On a Claude Team or Enterprise plan, an Owner adds the connector once in the organization's settings; each member then
selects "Connect" and approves with their own Durable sign-in.

Claude Code is not covered here: connect it with an [API key](../mcp-control.md#connect-a-client).

## Approve the connection

Approving takes an editor or an admin of the workspace. The connection reads and acts in **your** workspace.

1. When the chat product connects, your browser opens a Durable page headed "Connect" and the client's name, with a code
   such as `ABCD-EFGH`. **Keep this page open.** The code is valid for 10 minutes (`EAP_MCP_OAUTH_USER_CODE_SECONDS`).
2. Select **Approve in this browser**. Studio's **Approve a connection** page (`/connect/approve`) opens in a new tab.
   To approve from another browser or device instead, open `https://durable.example.com/connect/approve` there.
3. Sign in if Studio asks, type the code, and select **Continue**.
4. Check what is shown: the client's name, the host it returns to, and what it may do. If the page warns that "This
   browser did not open the chat product's sign-in page", approve only if you started this connection yourself.
5. Select **Approve** (or **Deny**).

What happens next depends on where you approved:

- **In the same browser:** Studio's tab says "Returning to …" and takes you back to the chat product, which finishes the
  connection. The first page, with the code, only reports that it went on elsewhere; close it once the product shows
  the connection.
- **In another browser or on another device:** Studio says so, and the first page notices within a few seconds and takes
  you back to the chat product. It must still be open.

Never approve a code that somebody else sent you: approving it connects **their** chat to your workspace.

## Manage and end connections

- **Your own:** **Settings → Profile → Connected apps** lists each app with what it may do, when it connected, when it
  was last used and when it expires. **Disconnect** ends it: its next request is refused. Runs it already started keep
  going.
- **Everybody in the workspace (admins):** **Settings → API keys**. Each connection is backed by a key marked
  **Connection**, which has no value to copy, with the connection listed under it (for example "ChatGPT (Alice)") and its
  own **Disconnect**. Revoking the key ends it too.
- **A whole product (client admins):** **Settings → Platform → OAuth clients → Disable** stops every connection of that
  client, in every workspace, at its next request. **Delete** ends them for good and removes the client
  ([Edit or delete a client](#edit-or-delete-a-client)).

With a membership source (the built-in account or ZITADEL), a connection also stops within about a minute of its
approver no longer being an editor or an admin.

| What | Default | Setting |
|---|---|---|
| Access token | 15 minutes; the product refreshes it by itself | `EAP_MCP_OAUTH_ACCESS_TOKEN_SECONDS` |
| Refresh token left unused | stops working after 30 days | `EAP_MCP_OAUTH_REFRESH_IDLE_DAYS` |
| A connection, at most | ends 90 days after approval; connect again | `EAP_MCP_OAUTH_GRANT_MAX_DAYS` |
| Active connections per workspace | 200 | `EAP_MCP_OAUTH_MAX_GRANTS_PER_TENANT` |

## Troubleshooting

After any failed attempt, start again from the chat product: each attempt has its own code.

**While connecting**

| You see | Cause | Fix |
|---|---|---|
| A Durable page "This connection cannot be started" | The redirect URI is not exactly one of the client's, or the client ID is unknown, disabled or deleted | Compare the client ID and the callback URL character by character. For a new URL, [edit the client](#edit-or-delete-a-client) and add it |
| The chat product reports `invalid_scope` | It asked for a scope the client or the platform does not allow | Ask for `architect`; tick `architect` on the client; check that `EAP_MCP_OAUTH_MAX_SCOPES` (default `mcp architect`) was not changed |
| `invalid_target` | The server URL in the product is not `<EAP_EXTERNAL_BASE_URL>/api/v1/mcp` | Enter exactly that: same host, no trailing slash |
| `invalid_request` | The product did not send a PKCE `S256` challenge | Use the product's OAuth sign-in, not a hand-made URL |
| `invalid_client` | The client is unknown, disabled or deleted, or it is a confidential client and the secret is missing or wrong | Use a public client and leave the secret empty (method `none`) |
| `access_denied` | The request was denied in Studio | Connect again |
| The product cannot find a sign-in, or asks for a token | OAuth is off (the OAuth paths answer 404), or the `/.well-known/` paths do not reach the API | Run the [two `curl` checks](#before-you-start-operator-once) |
| `rate_limited` (429) | Too many OAuth requests from one address (`EAP_MCP_OAUTH_REQUESTS_PER_IP_PER_MINUTE`) | Wait for the time in `Retry-After` |

**While approving**

| Studio says | Cause | Fix |
|---|---|---|
| "That code is not valid, or it has expired" | Mistyped or expired code, or OAuth is off | Check the code; start the connection again |
| "Too many attempts, try again in 15 minutes" | 10 wrong codes in 15 minutes, by one person or from one address | Wait |
| "This request was already decided" | The code was used. The same message appears when the workspace is at its connection limit | Connect again; if it repeats, end old connections |
| "Your account may not approve connections" | You are a viewer, or signed in by a method that cannot approve | Ask an editor or an admin |

**After approving**

| You see | Cause | Fix |
|---|---|---|
| The product still says it is not connected | The authorization code is single use and lasts 60 seconds: the way back was interrupted, or the waiting page was closed before approval from another device | Connect again from the product |
| The token request fails with `invalid_grant` | The code or refresh token is expired, already used, or its connection was ended | Connect again |
| A working connection stops | It was disconnected, expired, its client was disabled or deleted, or its approver lost the editor role. A refresh token used twice (more than 60 seconds apart) or a code used twice also ends the connection | Check **Connected apps**, then connect again |
| A tool answers `scope_required` | The connection asked for something outside `architect`, such as chatting with another agent, or the `architect` scope was removed from its client | Ask the Architect; if the scope was removed, a client admin ticks it again |
| No **OAuth clients** section in Settings | OAuth is off, your subject is not in `EAP_MCP_OAUTH_CLIENT_ADMINS`, or you are not a workspace admin | Check the three, and restart the API after changing settings |

## Reference

- [Operate over MCP](../mcp-control.md): every tool, the [OAuth routes](../mcp-control.md#connect-an-oauth-client-chatgpt)
  and [masking](../mcp-control.md#masking).
- [Configuration](../configuration.md): all `EAP_MCP_OAUTH_*` settings.
- [Identity and access](../iam.md#api-keys-in-the-policy-path): what the `architect` scope allows underneath.
- [Expose Studio and the API](../expose.md): proxies and public paths.
