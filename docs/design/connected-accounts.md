# Connected accounts: each person connects their own apps

Date: 2026-11-30. Status: reviewed, the open questions decided ([section 11](#11-decisions)); P1 is built ([setting up](../connected-accounts.md),
[what building it changed](#12-p1-as-built)); later phases are not. Migration head at the time of writing:
`0056_restore_quiesce`. Builds on [IAM](../iam.md),
[supervision](../agents/supervision.md), [MCP servers](../mcp-servers.md),
[guarded tool calls](../tools/guarded-tool-calls.md) and [knowledge-base sources](../kb-sources.md) (today's only
OAuth: `oauth2_client_credentials`, a tenant credential, no person).

## 0. Goal and summary

A person presses **Connect Google** once. Their Bot can then read their mail and write drafts, and later send (always
with their approval), then read Calendar and Drive. The same mechanism carries other apps, whether they sign a person
in (OAuth), take a personal key, or need nothing. It is set up from the Bot app and from Studio.

| Topic | Decision |
|---|---|
| Objects | An **app** is an integration the organisation added; a **connection** is one person's use of it; the **credential** behind a connection is one account at one provider, shared by that person's apps of that provider; a **delegation** lets one agent or workflow use one credential |
| Providers | Shipped, reviewed definitions in code (Google first). Each tenant registers its own OAuth client, the secret as a secret reference |
| Flow | Authorization code with PKCE (`S256`); the callback only parks the code, and the signed-in person who started the flow completes it with a one-time ticket |
| Storage | Refresh tokens and personal keys sealed with the platform key; access tokens in memory only |
| Use | The worker (and, for a person's own test, the API) takes an access token at call time and sends it as `Authorization: Bearer` to a server the provider definition allows |
| Whose account | Only a delegation lets a run use an account, interactive runs included. Never implicit |
| Approvals | Reads and private writes run under the delegation; anything that sends data outward asks the account's owner on every call |
| Privacy | A run that used a personal account shows its content to that person only |

"Connections" already means the tenant's data-source connections (`settings_connections`). This feature is **connected
accounts** in the API, the database and Studio; only the Bot app, whose contract says "connections", uses that word
for it.

## 1. Apps, providers and OAuth clients

### 1.1 The model

| Thing | Scope | Holds |
|---|---|---|
| **Provider definition** | shipped in code, versioned | authorize, token, revoke and userinfo endpoints; **resource hosts** (who may receive its tokens); the capability catalogue; protocol facts (PKCE, extra authorize parameters, whether a refresh rotates or invalidates) |
| **OAuth client** | one per tenant and provider | `client_id`, `client_secret_ref` (`secret:<name>`), enabled capabilities |
| **App** | tenant | slug, title, summary, kind (`oauth`, `personal_key`, `none`), provider and capabilities (OAuth) or key fields (personal key), the MCP server that uses it, the reviewed **tool map**, `bot_access` (`admin` or `any_owner`), enabled |
| **Connected account** (credential) | tenant, person, provider, provider account | sealed refresh token or key, granted scopes, status |
| **Connection** | tenant, person, app | which connected accounts the app may use, which is the default |
| **Delegation** | tenant, person, subject, app | the account, the capabilities, where it applies |

Gmail, Google Calendar and Google Drive are three apps of one provider: a person sees three rows with their own Connect
buttons, and signs in to one Google account whose scopes grow as they connect more.

**Integration kinds.**

| Kind | A person connects by | Stored | Sent to the server |
|---|---|---|---|
| `oauth` | the provider's sign-in page | sealed refresh token | a fresh access token |
| `personal_key` | a form with masked boxes the app defines | the values, sealed, per person; never shown again | the header the app defines (for example `Authorization: Bearer <key>`) |
| `none` | nothing | nothing | the server's own headers, as today. No connection and no delegation: choosing it per Bot adds its tools to the Bot's spec under the server grant |

**Who adds and who connects.** A tenant admin adds apps (`tenant.manage_connections`), from a **vetted list** shipped
with the platform (each entry: provider, managed server image by digest or exact remote URL, tool map) or from the
platform's [MCP catalog](../mcp-servers.md) for `personal_key` and `none` apps. Each person connects their own
account; nobody connects for somebody else, an admin included. There is no shared account: a credential used by
everybody is what tenant secrets and server headers already do.

**Capabilities** name what a person consents to, independently of the provider's scope strings:

| Capability | Class | Google scope (verify, section 1.3) |
|---|---|---|
| `identity` (always) | - | `openid email` |
| `gmail.read` | read | `gmail.readonly` |
| `gmail.draft` | private write | `gmail.compose` |
| `gmail.send` | outward | `gmail.send` |
| `calendar.read` | read | `calendar.readonly` |
| `calendar.write` | outward (invitations reach others) | `calendar.events` |
| `drive.read` | read | `drive.readonly` |
| `drive.file` | private write (sharing is a separate outward tool) | `drive.file` |

The first releases enable reading and drafts; `gmail.send` is enabled later (decision 5). Until then the tool map offers
no sending tool, although the `gmail.compose` token could send.

**The scope is not the control.** Google has no draft-only scope: `gmail.compose` also allows sending. So `gmail.draft`
is enforced by the platform: every tool of an app is listed in the app's **tool map** with one capability, an unmapped
tool is not offered, and a tool's class decides the approval (section 6). A server's own tool hints never change it.

**Rejected.** Provider definitions typed by an admin (generic OIDC with free endpoints): an admin could point a
"Google" client at their own token endpoint or send people's tokens to their own host; new providers are code, with
review. A platform-wide OAuth client shared by tenants: tenants have separate secrets and providers (the
tenant-provisioning decision), one tenant's verification or revocation would affect all; a deployment with one tenant
loses nothing. One connection per scope: a person would sign in once per capability, and the contract's accounts are
per app.

### 1.2 Tenant secrets

The client secret is entered through Studio's masked input (or `secrets.request`) and stored as an ordinary tenant
secret. Only the token broker resolves it. A secret named by an OAuth client is **reserved**: no agent or workflow
grant, header reference or tool argument may name it (`secret_reserved`). When tenant provisioning's secret `purpose`
lands, these secrets take their own purpose and the name check goes away.

### 1.3 Operator facts to verify before the first connect

Read from Google's public pages on 2026-11-30; check again in the Google console, since none of this is under the
platform's control.

| Fact | Consequence |
|---|---|
| `access_type=offline` returns a refresh token on the first exchange; `prompt=consent` asks again | Send both on every authorize request, so a reconnect always yields a refresh token |
| An External consent screen in **Testing** issues refresh tokens that expire in 7 days (beyond identity scopes) | A weekly "reconnect". Publish the app (in production), or make it Internal |
| An External app in production that is not verified shows an **"unverified app" warning** before consent, and is limited to a **number of users** (commonly stated as 100). **Verify both in the console**, and that such an app keeps long-lived refresh tokens with restricted scopes | The first deployment accepts the warning (decision 1). The cap matters before other people connect |
| Tokens also stop on 6 months without use, a password change (Gmail scopes), a Workspace admin restriction, session-control policy, or more than 100 live refresh tokens per account and client | `needs_reauth` is a normal state, not an error |
| `gmail.readonly`, `gmail.compose`, `gmail.modify` are **restricted** scopes; `gmail.send` is sensitive | External apps need verification, and server-side use of restricted data a yearly security assessment (CASA). Internal and personal-use apps are exempt from review; whether CASA is also waived for Internal apps is **not verified** |
| The discovery document advertises PKCE `S256`; the web-server guide does not describe it and still lists a client secret | Send both |
| Revocation is documented as removing every scope the project holds for the account (**read from a summary only, verify**) | Disconnecting one Google app ends them all (section 7) |
| Google's API user-data policy limits what may be done with mail content | Mail content reaches the tenant's model provider; the operator must accept that and publish a privacy notice |

**The first deployment** is an External app **in production**, connected by its owner's account only. Restricted-scope
verification is deferred until other people connect. Nothing on the platform restricts who may connect for this reason:
keeping it to the owner is an operating rule.

**The app type is not part of the design.** The platform stores a client id and a secret reference and never records or
branches on External, Internal, Testing or verification state. Moving to Internal later is configuration only: change it
in the Google console, and if that needs a new OAuth client (an Internal app belongs to the Workspace organisation's
project), enter its id and secret, after which people reconnect (section 7). No code or schema change.

## 2. The connect flow

Redirect URI, registered at the provider exactly:
`<EAP_EXTERNAL_BASE_URL>/api/v1/oauth/callback`. Without `EAP_EXTERNAL_BASE_URL` connecting is refused
(`external_base_url_unset`). It is a route that takes no platform credential ([exposure](../expose.md) lists it when
built) and must be reachable by the person's browser; a deployment with an access proxy in front of the API must let the
browser through to that path.

1. **Start** (a signed-in person): `POST /api/v1/me/apps/{app}/connect` with `return_to` (a **name**, `studio` or `bot`,
   looked up in `EAP_ACCOUNT_RETURN_URLS`; never an address) and `another_account`. The API stores a flow row: hash of a
   random `state` (256 bits), tenant, the person's subject, app, provider, requested scopes, the PKCE verifier (sealed),
   `return_to`, expiry in 10 minutes. It answers the authorize URL.
2. **Callback** (unauthenticated): `GET /api/v1/oauth/callback?code&state`. It consumes the state once (a conditional
   update; unknown, used and expired answer the same page), stores the **code sealed** on the flow with a new random
   one-time **ticket** (its hash), and redirects to the return URL with `flow` and `ticket` in the fragment. No code is
   exchanged and nothing is connected.
3. **Complete** (a signed-in person): `POST /api/v1/me/connect-flows/{flow}` with the ticket. Only if the caller's
   tenant and subject equal the flow's, the ticket matches and the flow is unexpired does the API exchange the code (with
   the verifier), read the provider account id and address, seal the refresh token and create or update the rows. One
   attempt.

**Why two steps.** `state` alone does not stop account-linking CSRF: an attacker starts a flow and sends the authorize
URL to a victim; the victim consents; the victim's mailbox would be linked to the attacker. Here the ticket lands only
in the victim's browser, where the client is signed in as the victim, and completion needs ticket **and** starter: the
attacker has no ticket, the victim is not the starter. Rejected: a session cookie set at start (start is called by a
client's server, not by the browser that follows the URL, and the platform API is bearer-only); binding to the platform
token (the browser's redirect carries none).

**Incremental consent.** Connecting an app on an account that is already connected sends `include_granted_scopes=true`,
`login_hint` and the union of scopes. If the person signs in as a different provider account, it is refused
(`account_mismatch`) unless `another_account` was asked. Scopes actually granted come from the token response: a person
may untick one, and the capability then shows as not granted.

A callback carrying `error` (the person said no) ends the flow and returns with `status=failed`. The callback, the flow
routes and the token calls are rate limited per person and per tenant.

## 3. Storage

One migration in `eap_db`; all SQL in `eap_run_store`, every query filtered by tenant.

| Table | Columns (key ones) |
|---|---|
| `integration_oauth_clients` | tenant, provider (unique pair), client id, client secret ref, enabled capabilities, revision |
| `integration_apps` | tenant, id, slug (unique), kind, provider, capabilities, key fields, MCP server id, tool map, tool snapshot, `bot_access`, enabled, revision |
| `connected_accounts` | tenant, id, **person subject**, provider, **provider account id** (unique per tenant, subject, provider), display address (sealed), credential (sealed), key id, granted scopes, status `active` / `needs_reauth` / `revoking` / `revoked`, status reason code, `token_version`, `refresh_lease_until`, connected, updated, last used, revoked |
| `app_connections` | tenant, person, app, account, `is_default` (one per person and app), connected at |
| `account_delegations` | tenant, id, person, subject kind (`agent` / `workflow`) and id, app, account, capabilities, triggers (`interactive`, schedule ids, webhook trigger ids, personal key ids), subject surface hash and version, status `active` / `needs_reconfirm` / `revoked`, granted at, by, revoked at |
| `oauth_flows` | as in section 2; pruned after a day |

For `personal_key` the "provider account id" is a random id per connection.

**Encryption.** `eap_secrets.Keyring` (AES-256-GCM under `EAP_SECRETS_KEY`), associated data
`<tenant>/account/<row id>/<field>`, a new context function beside `tenant_secret_context`, so a ciphertext cannot be
moved to another row, tenant or field. Rotation is the platform's: add the new key, keep the old in
`EAP_SECRETS_OLD_KEYS`, run a new idempotent reseal command that covers these rows, then drop the old key; startup of
the command reports rows still under an old key. When per-tenant data keys arrive, these rows move with tenant secrets.
Rejected: a separate key for this feature (a second key to manage, in the same process environment, for no isolation);
storing the refresh token as a tenant secret (tenant secrets are named, listable and grantable to agents).

**Personal data.** The display address is returned only to its owner and never written to logs, audit details, run
events, spans or error text; the same holds for provider account ids. Elsewhere an account is named by its row id.
(Audit rows already carry the actor's own platform e-mail, `detail.actor_email`; that is a different field and stays.)

**Access tokens** are held in process memory with their expiry, keyed by `(account id, token_version)`, and are never
persisted, recorded as a DBOS step input or output, or put in run events, side-effect results, traces or tool results.

## 4. Use: from a tool call to the provider

### 4.1 Declaring the need

The app, not the MCP server row, declares it: `integration_apps.mcp_server_id` plus provider, capabilities and tool
map. A server bound to an app:

- is only valid if its URL's host is in the provider's resource hosts (exact match, `https`), or it is a managed server
  installed from the vetted list (image pinned by digest);
- may not carry its own `Authorization` header;
- cannot have its URL, image or tool map changed in place: the change creates a new app revision, and delegations go to
  `needs_reconfirm`.

Tool definitions come from the app's reviewed **snapshot** (taken when the admin adds or updates the app), so listing
tools needs nobody's token, and a server that changes its tools changes nothing until an admin reviews it. Replacing
discovery this way for app-bound servers is a workflow-layout change and goes behind a `DBOS.patch` marker.

### 4.2 The token broker

A new package, `packages/connected-accounts` (`eap_connected_accounts`): provider definitions, the OAuth protocol
client and the broker, over a store protocol implemented in `eap_run_store`. It imports `eap_secrets` and
`eap_schemas`, no web framework, DBOS or agent code; the API and the worker use it (new import-linter contracts).

Inside the existing guarded call, in the `call_tool` step, after the side-effect key is reserved and where headers are
opened today:

1. Check the delegation **live** (not a start-time set): active, covers this subject, trigger and capability, subject
   surface still matches (section 5.3); the account is `active` and its granted scopes include the capability's.
2. Check the person is still a member. The worker holds no membership source, so it asks the API, as run-subscription
   delivery does; the answer is cached 60 seconds; no answer means no.
3. Return a cached access token with more than 60 seconds left, else refresh.
4. Send the call with `Authorization: Bearer <token>` over the guarded HTTP client (host re-checked at connect, no
   redirects). The token joins the redaction variants of the answer, as header secrets do.

A refusal is the guard's usual tool result with a stable code (`account_not_delegated`, `account_needs_reauth`,
`account_capability_missing`, `account_check_unavailable`), a run event naming app and code only, and nothing is sent.
Replay never takes a token: a recorded step is not re-run, a reserved side effect ends `needs_attention` first.

**Concurrency.** Refresh takes a lease on the row (`UPDATE … SET refresh_lease_until` where free, 30 seconds), calls the
provider outside any transaction, and writes back conditional on `token_version`. Losers wait briefly and re-read. A
rotated refresh token is stored before the new access token is used. Rejected: an in-process lock (several processes
refresh); an advisory lock or `SELECT … FOR UPDATE` held across the provider call (it pins a pooled connection for a
network round trip). Rejected: a token service in the API that the worker calls: a deploy keeps the API down while
in-flight runs drain, and access tokens would cross the network.

**Failures.** `invalid_grant` sets `needs_reauth` (conditional on the same `token_version`, so a stale failure cannot
undo a reconnect), clears the cache, writes an audit row and raises one attention item for the person (the Bot app's
attention list, a Studio badge); delegations stay and work again after reconnect. `invalid_client` marks the **OAuth
client** broken for the tenant and leaves accounts alone. Timeouts and 5xx change nothing and fail the call as
retryable. A provider 401 on a call drops the cached token and refreshes once for the next call; the call that failed is
not repeated if it may have had an effect.

**Providers that invalidate the old access token on refresh** (GitHub App expiring user tokens do): a per-process cache
makes processes invalidate each other. The definition says so, and such a provider keeps its current access token
sealed on the account row, written under the same lease, until it expires. This is the one exception to "memory only"
(decision 4), only for definitions that declare it; Google stays memory only.

### 4.3 Egress

Token, revoke and userinfo calls use an `OutboundPolicy` restricted to the provider definition's hosts. Tokens go only
to the resource hosts or a vetted managed server. A managed server's pod must reach the provider and nothing else:
today's catalog network rule pins the DNS answers taken at start, which breaks for providers whose addresses move. P4
therefore adds an egress proxy with a host allowlist for vetted servers; until it exists the packaged server runs with
the public-internet rule and the vetted image is the control.

Inside the cluster the token travels to a managed server over HTTP on the network policy's allowed path, like today's
headers.

### 4.4 Which server

Facts from public pages and source on 2026-11-30; the spike in P2 confirms them against a test account.

| Candidate | Per-request bearer? | Notes | Verdict |
|---|---|---|---|
| Google's hosted Workspace MCP servers (`gmailmcp.googleapis.com/mcp/v1`, and Calendar, Drive) | Yes by the configuration page's wording, not stated outright | Streamable HTTP; no pod; token goes only to Google; Gmail offers drafts **and** send; availability, terms and acceptance of a third-party client's token **unverified** | Tried first: spike in P2 (decision 2) |
| `taylorwilsdon/google_workspace_mcp` (MIT) | Yes: `MCP_ENABLE_OAUTH21=true`, `EXTERNAL_OAUTH21_PROVIDER=true`; with `WORKSPACE_MCP_STATELESS_MODE=true` writes nothing to disk | Source read: it accepts any Google access token whose userinfo lookup returns an e-mail, with no audience check, so only the platform may reach it; wants a client id; `--tools`, `--read-only`, `--permissions` narrow it. Its default OAuth-proxy mode stores Google tokens and must **not** be used | The packaged server of P4 |
| `GongRzhe/Gmail-MCP-Server` | No: local credential files, stdio | Archived | No |
| `googleworkspace/cli` | Takes a token by environment; no MCP server seen | | No |
| A thin adapter of our own | By construction | Code to own and keep current | Only if both candidates fail |

Also to confirm in the spike: that the managed runtime's proxy forwards `Authorization` to the server.

## 5. Whose account a run uses

### 5.1 One rule

**A run uses a person's account only through a delegation that person made**: this subject, this app, this account,
these capabilities, this kind of start. The person is the one at the top of the chain (`on_behalf_of`; a personal key's
owner).

| Start | Delegation needed (trigger) | Whose |
|---|---|---|
| A person's conversation turn or manual run, and the runs it starts | `interactive` | that person's, never the author's |
| A schedule | that schedule's id | the one person bound to this schedule and app |
| A webhook delivery | that webhook trigger's id | the same |
| A personal API key | that key's id | the owner |
| A tenant API key, an external `run` key, an evaluation | none possible | refused |

For schedules and webhooks at most one active delegation per `(trigger, app)`: a second person is refused
(`trigger_already_delegated`). A run with no delegation is refused, and a conversation's run offers the person a card:
**"Allow Mail Bot to read your Gmail and write drafts?"** Only that person can answer it (being that person is enough;
it asks for no `approve` right on the agent); approving creates the delegation and the call proceeds.

Rejected: implicit use of the actor's own account in interactive runs (any shared agent somebody else wrote could read
the mailbox of whoever chats with it); the schedule's creator as an implicit identity (creating a schedule is not
consent, and schedules are edited by others); delegating to a Bot "and everything it runs" (not auditable, and it
widens silently).

### 5.2 Chains

As with agent-bound grants, every agent run uses its own delegation. A child agent run, or a workflow's agent step,
needs a delegation to **that** agent by the same person with the same trigger; a child of an agent run is further capped
by the parent's capabilities. Wrapping an agent in a workflow gives it nothing.

### 5.3 With grants, publishing and approvals

- **Both are needed.** The agent-bound grant says the tenant lets this agent use the server; the delegation says the
  person lets it use their account. For an `oauth` or `personal_key` app with `bot_access: any_owner` (the admin's
  choice when adding it) a valid delegation also satisfies the server grant, since the server carries no tenant
  credential: a Bot's owner can then give it their own app without an admin. For a `none` app with `any_owner`, giving
  the app writes the server grant (the admin authorised that in advance), and only a server without stored credentials
  may be `any_owner`. With `admin`, the admin grants the server as today.
- **Publishing never delegates.** An admin's approval of a publish writes server grants, never a delegation.
- **Widening needs the owner again.** A delegation records the subject's *surface*: the items of
  [Always asked](../agents/supervision.md#always-asked-a-change-that-widens-what-runs-can-use) (secrets, servers, tools,
  hosts, agents and sub-workflows, run-time URLs). A published version that adds to it sets the delegation
  `needs_reconfirm`; the account calls are refused until the owner confirms a card that lists what is new. Another
  person's approval of the publish does not count, whatever `change_approval` says. A draft run uses a delegation only
  if the draft's surface is within it. Changing instructions alone does not ask; section 6.2 is what protects there.
- **Revocable** at once: the check is live at each call.
- **Shown on cards.** A publish, schedule or run approval card names every delegation the subject holds that applies
  ("uses *your* Gmail: read, drafts" to its owner; "uses a member's Gmail" to others).

### 5.4 A Routine that reads mail every morning

The Bot app gives the Bot the Gmail app (delegation to the Bot, `interactive`). The person asks for a morning summary;
the Bot saves a workflow and asks to activate its schedule. The card says it will read their Gmail every day at that
time. Their approval creates the schedule and the delegations for the routine workflow and its agent step with that
schedule id. Anyone else approving creates the schedule without delegations. At 07:00 the run acts for nobody, finds
the delegation bound to the schedule, and reads. If the token is dead, the run ends with outcome `attention` and the
person is asked to reconnect.

## 6. Approvals and untrusted content

### 6.1 By class

| Class | Examples | Per call |
|---|---|---|
| read | search and read mail, list events, read files | no (the delegation is the consent) |
| private write | create or change a draft, a private file | no by default; an agent's `approvals` may require it |
| outward | send, reply, forward, share a file, invite attendees | **always**, by the account's owner |
| destructive | delete, trash | always, by the owner; not in the first tool maps |

An outward approval is decided only by the delegation's person: not by an admin, another approver or an API key
(`approvals:own` included). It is a new condition in the one approvals service. The card shows the exact arguments
(recipients, subject, body) and the call runs only with those arguments. A timeout denies. Outward tools are refused in
evaluations and, in the first version, in workflow tool steps (a workflow's approval step may be decided by somebody
else); a Routine sends through an agent step, whose call waits for the owner.

### 6.2 Prompt injection

Mail, events and files are written by other people. After a run (or its conversation) has received a result of a read
capability, it is marked **tainted**; children started by it inherit the mark. In a tainted run every model-chosen call
that can reach outside the platform needs the owner's approval, whatever the spec says: outward app tools,
`http.request` with any method (a GET carries data in its URL), web fetch tools, MCP tools not classified read-only by an
app's tool map, publishing, scheduling, and agent or workflow tools whose surface has such a call. Private writes,
platform reads and the app's own read tools do not.

In a workflow, a step's destination is written by the published definition, not chosen by a model, and any new
destination is a widening (5.3); so definition-written steps run as published, with mail content as data. A destination
computed from that data is already a run-time URL and asks.

This does not make injection harmless: injected text can still shape a summary or a draft a person later sends. Drafts
are the person's to read before sending.

### 6.3 Who may see the run

Run content is readable today by anyone with `read` on the agent, a tenant viewer included. That cannot hold for mail
(decision 3: admins see that a run happened, not its content).
A run that took a token is marked private to the delegation's person, and so are its ancestors and children and their
conversation: events, output, tool results, trace and log content, memory and approval arguments are served to that
person only. Others, admins included, see status, times, cost, app and codes. Eval-from-trace, scorers and Architect
reads treat a private run as unreadable. Memory written by a private run is scoped to that person's resource. The data
still sits in the database and its backups, and the operator's database access is outside this rule.

## 7. Revocation and lifecycle

| Event | What happens |
|---|---|
| **Disconnect an app** | Its connection and delegations end. If no other app uses the account, the credential is disconnected. Because a provider revocation is account-wide, Studio and the Bot app first name the other apps that will end; the person confirms, and they end too |
| **Disconnect an account** | Status `revoking` (unusable at once), call the provider's revoke endpoint, delete the sealed credential. If revoke fails, retry for 24 hours, then delete anyway and say the person should remove access in their provider account |
| **Delete a personal key** | Delete; the app was never able to be asked |
| **Person leaves the tenant** | Removal through the members API disconnects at once. For changes made in the identity provider, the membership check at each token use refuses within 60 seconds and an hourly sweep disconnects after 24 hours of a definite "not a member" (never on an unanswered check) |
| **Agent or workflow deleted** | Its delegations go |
| **App disabled / removed** | Disabled: refused, kept. Removed: delegations and connections go; credentials no app uses are disconnected |
| **Platform key rotation** | Section 3 |
| **Client secret rotation** | Write the new value to the referenced secret; the broker reads it at each exchange; accounts are unaffected. A new client **id** orphans every refresh token: the change asks the admin to confirm and sets those accounts `needs_reauth` |
| **Tenant suspended / deleted** | Refused; purge disconnects each account first |
| **Database restore** | Restored rows may hold tokens already revoked or rotated: they fail as `needs_reauth`. Accounts disconnected after the backup are disconnected again from the audit log |

**Audit.** `connected_account.connect`, `.disconnect`, `.needs_reauth`, `account_delegation.grant`, `.reconfirm`,
`.revoke`, `.use` (first use per run), `.use_refused` (reason code), and the app and OAuth client changes. Details:
actor, app, provider, account and delegation row ids, capabilities, trigger kind, code. Never a token, key, code, state,
ticket, address or provider account id.

## 8. Surfaces

### 8.1 Platform API

Controller, service, store, as [API layering](../api-layering.md) requires; every decision through
`services/authz.py`. "A person" means a person's own sign-in: API keys (personal ones included), run tokens, webhooks
and the loopback dev bearer outside development are refused.

| Route | Who |
|---|---|
| `GET /api/v1/apps`, `/apps/{id}`, `/app-directory` | tenant `read` |
| `POST` / `PATCH` / `DELETE /api/v1/apps`, `PUT /api/v1/oauth-clients/{provider}` | admin, a person |
| `GET /api/v1/me/connections`; `POST …/me/apps/{app}/connect`, `…/connect-flows/{flow}`, `…/apps/{app}/disconnect`, `…/accounts/{id}/default`, `/check`, `/disconnect`; `GET …/disconnect-preview` | a person, own only |
| `GET` / `POST` / `DELETE /api/v1/me/delegations` (filter by subject) | a person, own only; creating also needs `run` on the subject |
| `GET /api/v1/iam/members/{id}/connections`, `DELETE` | admin: app, status and dates only; may disconnect, never connect, read or delegate |
| `GET /api/v1/oauth/callback` | anyone; section 2 |

Another person's or tenant's id reads as 404.

**MCP control and the Architect.** No tool connects, disconnects or delegates. One read tool lists the tenant's apps so
the Architect can draft an agent that uses one; it never sees connections.

### 8.2 Studio

- **Settings → Apps** (admins): the directory, add and configure an app, OAuth client with the redirect URI to copy and
  the secret by masked input, tool map review with capability and class, who may give it to Bots.
- **Settings → Connected accounts** (each person): one row per app with **Connect**, status (Connected, Needs reconnect,
  Revoked), accounts and default, Disconnect with the preview, and "Used by" (delegations, revocable).
- Agent and workflow pages show their delegations beside the grants; the approval inbox shows the cards of 5.1 to 6.

The list pattern (one row, one button, one status) is the common one; no other product's name, branding or artwork.

### 8.3 The Bot app (the Bot API server's mapping)

The Bot API server calls the platform with each person's own access token and holds no provider token, key or secret of
this feature; typed keys pass through it once and are never logged. Today it answers these operations as fixed or empty.

| Client operation | Platform | Filled | Fixed |
|---|---|---|---|
| `listApps`, `getApp` | apps | `id` slug, `title`, `source: catalogue`, `directoryEntryId`, `summary`, `connectsWith` (`sign-in`, `key`, `nothing`), `hasCredential` (client set), `signIn`, `accountMode: personal` (null for `none`), `ownerGrants`, `everyBot: false`, `tools` (name, `ref`, description, `effect`, `destructive`, `grantedTo`), `withdrawn` | `address: null`, `vendor`, `logo` (own icon or null), `sharedAccountConnected: false`, `sharedOnly: false`, `dynamicClient: false`, `entraScope: null` |
| `listAppDirectory`, `createApp` (from the directory, admin) | vetted list, `POST /apps` | entries | `createApp` from an address: refused (Studio only) |
| `getAppSetup`, `getAppsSetting` | - | `redirectUri` | `directoryAvailable: false`, `directoryProvider: null`, `authorizesPerAction: false`, `botsMayCallBack: false`, `lockedDown: true` |
| `listConnections`, `getConnection` | my connections | `appId`, `connectedAt`, `revoked` (any status but `active`), `scope` (capability names), `canAddAccount`; for key apps `check` | `check: null` for OAuth |
| `connectApp` | connect | OAuth: `consent` + `authorizationUrl`; key: `form` with `fields`, `guide`, then `values` → `connected` with `verified`; already connected: `connected` | `returnTo` `connections` or `apps`; `desktop` refused |
| (new page, not a client operation) | complete flow | `/auth/connected` on the Bot API server receives `flow` and `ticket`, completes with the signed-in session, redirects to the app's connection page with `status` | |
| `confirmConnection` | my connection | `connected`: the platform's status | no provider call |
| `recheckConnection` | check | key apps: `verified`, `verifiedAt`, `checkedAction` (the app's safe read tool, else null) | OAuth: refused, nothing to check |
| `disconnectApp`, `getConnectionDisconnectPreview` | disconnect | `revocationRequested`; `alsoEnds` | `uncheckedCount: 0` |
| `getConnectionAuthorizations`, `authorizeConnectionAction` | capabilities; connect | each tool `authorized`, `needs-consent` or `needs-admin` (capability not enabled) | `authorize` starts the incremental consent |
| `listConnectedAccounts` | accounts | `id`, `identity` (owner only), `label`, `isDefault`, `connectedAt` | one page |
| `makeConnectedAccountDefault`, `disconnectConnectedAccount` | default; disconnect | `remaining`, `connectionEnded`, `revocationRequested` | |
| `listBotApps`, `getBotApp` | apps + my delegations for the Bot | `state` (`ready`, `not_connected`, `reconnect` including `needs_reconfirm`, `not_granted`, `owner_grantable`, `disabled`), `connect`, `granted`, `needsConnect`, `connectedAt`, `ownerGrants` | `accountHolder: you`, `asksFirst: false`, `pendingRequest: null` |
| `giveBotApp`, `takeBackBotApp`, `listBotGrants`, grant changes | delegate / revoke, and add or remove the app's tools in the Bot's spec | `actions` → capabilities | shared connections and access requests: unsupported |

`giveBotApp` is the **per-Bot choice**: it delegates the default account (the delegation pins that account; changing the
default later changes nothing) to that Bot, `interactive`, with the read and private-write capabilities, or the actions
named. It edits the spec only for an owner who may edit and publish the Bot; otherwise it refuses. Take back revokes the
person's delegations for the Bot and its routines. The feature flag `connections` turns on with P3.

## 9. Security review

| Threat | Answer |
|---|---|
| Injected instructions in mail | Section 6.2: taint, owner approval for every outward call, read-only otherwise |
| Account-linking CSRF, replayed callback | Two-step completion, single-use state and ticket, 10 minutes, PKCE (section 2) |
| Open redirect | `return_to` is a configured name |
| Code or token in logs | Callback query strings are kept out of access logs for that route; errors name the call and status, never a body; tokens join redaction; none in DBOS records, events or traces; a test greps all of them for a canary token |
| Token sent to the wrong host | Resource hosts or vetted image only, no redirects, DNS re-check, URL or image change needs re-consent |
| A malicious or buggy MCP server | It receives one short-lived access token per call and can use every scope the account granted until it expires: hence vetted servers only for OAuth apps. For `personal_key` it receives the key: the connect form names the host |
| Admin abuse | Admins cannot connect for, delegate for, approve for or read a person's runs. An admin chooses servers: vetted list for OAuth; and the operator controls the code and the database, which this does not defend against |
| Database theft | Credentials are sealed; the key is not in the database |
| Cross-tenant | Tenant in every query and in the associated data; delegation, account, app and run must agree on tenant; isolation tests with the same subject string in two tenants; one provider account may be connected by several people or tenants, each its own row and token |
| Subject confusion | Rows key on the principal's stable subject; e-mail subjects (the legacy Access provider) cannot connect |
| Public export | Provider definitions and the vetted list are product code with no operator names, hosts or ids; client ids and secrets are data |

## 10. Phases

Each phase is shippable, off until configured, and tested against a fake provider and a fake MCP server (no real
Google account in CI).

| Phase | Scope | Acceptance tests |
|---|---|---|
| **P1 platform core** | migration, `eap_connected_accounts`, Google definition, OAuth clients, OAuth apps, flow, storage, refresh, lifecycle, audit, API, Studio Apps and Connected accounts | state and ticket single-use and expiring; another person and tenant cannot complete (404); attacker-starts-victim-consents ends unconnected; PKCE verified by the fake; two processes refresh once; rotated token stored first; `invalid_grant` → `needs_reauth` and a stale one is ignored; disconnect revokes then deletes, and retries; canary token and address absent from logs, audit, events; reseal after rotation; keys and run tokens refused |
| **P2 use** | spike of Google's hosted servers, then tool snapshot and map, broker in the worker, delegations, cards, approvals by owner, taint, private runs; read and drafts only | no delegation → refused and nothing sent; each trigger kind; tenant key and eval refused; second person on a schedule refused; widening sets `needs_reconfirm`; outward call waits, only the owner decides; tainted run asks before `http.request`; viewer and admin cannot read a private run, its parent or conversation; recovery does not call twice or record a token; the morning Routine of 5.4 end to end |
| **P3 Bot app connections and per-Bot choice** | the mapping of 8.3, `/auth/connected`, `personal_key` and `none` apps | contract tests validate every mapped operation; connect, return, list, default, disconnect with preview; key form values never logged or returned; give and take back change delegation and spec; a Bot not given the app cannot use it; reconnect state shows after a forced `invalid_grant` |
| **P4 packaged Google server** | the vetted managed server pinned by digest, egress proxy, Calendar and Drive apps | server starts in stateless external-provider mode and writes nothing; calls without a bearer fail; only the platform reaches the pod; egress to another host fails; tool map matches the image's tools (a new tool is not offered) |
| **P5 second provider: GitHub** | GitHub App user tokens with the official GitHub MCP server | added as a definition plus a vetted entry with no change to the broker, flow or UI beyond what a definition declares; rotation under concurrency across two processes; sealed shared access token expires and is replaced; revoke; a Google token is never sent to GitHub |

**Why GitHub second:** its official MCP server already takes a per-request bearer, it supports PKCE, and its expiring,
rotating, mutually invalidating tokens exercise exactly what Google does not. Notion was considered: its public OAuth
page states neither PKCE nor a revoke endpoint. Outlook and Slack follow the same recipe.

## 11. Decisions

Decided by the operator on 2026-11-30.

| # | Question | Decision | Why |
|---|---|---|---|
| 1 | Google app type | Only the owner's own account for now: an External app in **production** (not Testing), accepting the "unverified app" warning. Restricted-scope verification waits until other people connect (section 1.3). A later move to Internal is configuration only | Testing expires refresh tokens after 7 days; verification is not worth it for one account |
| 2 | Which Google server | Try Google's hosted Workspace MCP servers first (spike in P2); keep P4, the packaged open-source server, either way | No pod and the token goes only to Google, but unproven |
| 3 | Private runs | Hidden from admins too: they see that a run happened, not its content | Mail is the person's, whatever their colleague's role |
| 4 | Providers that invalidate the access token on refresh | A sealed access token only for definitions that declare it (GitHub); Google memory only. No separate answer was given: the recommendation stands | Otherwise processes invalidate each other's tokens |
| 5 | Sending | Read and drafts first; `gmail.send` later | Use the owner-only approval card in practice before anything leaves a mailbox |

## 12. P1 as built

Where the build differs from the text above, or settles what it left open.

| Topic | As built |
|---|---|
| Refresh across processes (4.2, P1 test "two processes refresh once") | Access tokens stay in each process's memory, so each process refreshes for itself. The lease makes sure two never refresh one account at the same time and that a rotated token is stored before anyone uses the next one; within one process, concurrent callers share one refresh |
| Delegations (3, 5) | `account_delegations`, the app's MCP server, tool map and tool snapshot arrive with P2 and its migration |
| App kinds | Only `oauth` apps can be added; `personal_key` and `none` are P3 |
| Routes (8.1) | The default account is per app: `/me/apps/{app}/accounts/{id}/default`. `GET /oauth-clients` gives the admin page each provider, its redirect URI and client |
| Disconnecting an app | The request names the other apps that end with it (`also_ends`), else 409 `disconnect_confirm_required` |
| Maintenance | Revocation retries, flow pruning and the membership sweep run in the API processes |
| Reserved client secret (1.2) | Configuration that names it answers `secret_reserved`; at run time such a reference reads as a missing secret |
| MCP read tool (8.1) | Comes with P2 |
| Database restore (7) | A restored row with a dead token ends as `needs_reauth`. Re-applying later disconnects from the audit log is **not possible** as written, since the log is restored with the database; after a restore, check the provider's own account page. Open |
| Grants that are not kept (2) | When a completion fails after the code exchange, the new grant is revoked, unless the tenant already holds a connection to that provider account (a revocation is account wide and would end it). A userinfo failure leaves the account unknown, so that grant is not revoked |
| Somebody else completing (2) | Presenting the ticket as anybody but the starter ends the attempt (404). Without the ticket nothing changes |
| Reconnect during a disconnect (7) | Refused (`account_disconnecting`) while the account is `revoking` |
| Refresh lease (4.2) | Fenced: a refresh writes only while its lease is still the one it took |
| Membership sweep (7) | Asks the membership source about its own subjects only (`<source>:<id>`); anybody else is never disconnected by it |
| For P2 (4.2) | The API builds a token broker per request, so its token cache and per-account locks are shared by nothing. P2's token use needs one broker per process (as the design says) and must not reuse that wiring |

