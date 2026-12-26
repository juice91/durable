# Identity and access (IAM)

The API authenticates through plug-ins. Core ships only the interfaces (`packages/iam`, package `eap_iam`); every
implementation is a separate distribution found through entry points. The design is
an internal design note; this page is what runs today (phases P0a and P0b).

| Entry-point group | Interface | Plug-ins today |
|---|---|---|
| `eap.iam.identity` | `IdentityProvider` | `apikey` (tenant and personal `pos_` keys, and the Architect run token), `cfaccess` (the Cloudflare Access JWT, e-mail as the user), `devloopback` (the dev bearer, loopback only), `localadmin` (the one built-in admin account: [admin-account.md](admin-account.md)), `webhook` (an inbound webhook delivery, authenticated by its HMAC signature) |
| `eap.iam.policy` | `PolicyEngine` | `openaccess` (transitional: every authenticated user is admin), `openfga` (per-user authorization: see "OpenFGA" below) |
| `eap.iam.membership` | `MembershipSource` | `zitadel`, `localadmin` |
| `eap.db.migrations` | Alembic script location | `localadmin` (run by `eap-db plugins upgrade`) |

**The default policy is `openaccess`** (`deploy/k8s/configmap.yaml`): every signed-in user is an admin, and neither roles
nor per-resource grants are enforced. That suits a trial only. To enforce roles (admin, editor, viewer) and per-resource
grants, run your own OpenFGA server and follow [Switching to OpenFGA](#switching-to-openfga).

## What a plug-in declares

The platform never asks which identity provider signed a person in. An identity plug-in says what its sign-ins are in a
`sign_in_declaration` attribute of its provider (`eap_iam.SignInDeclaration`); the identity chain puts it on every
principal that provider makes (`Principal.sign_in`). A provider that declares nothing gets the default, which signs in
no person. A new identity provider therefore needs no change in the core or the API.

| Field | Meaning | Default |
|---|---|---|
| `personal_api_keys` | the sign-in is a person who may make [personal API keys](#personal-api-keys) | `False` |
| `connected_accounts` | the sign-in is a person who may connect accounts of their own ([connected accounts](design/connected-accounts.md)). Say so only when the subject is a stable id that is never given to somebody else (not an e-mail address): the stored credentials follow the subject | `False` |
| `subject_prefix` | what every subject starts with (`zitadel:`). An admin's bare member id is looked up under the prefixes of the configured providers that declare `connected_accounts` | none |
| `display_name`, `sign_in_label` | how the sign-in reads to people (`ZITADEL`, `ZITADEL single sign-on`) | none |
| `account_url` | the person's self-service account page at the identity provider | none |
| `subject_label` | for subjects nobody can read: how to introduce one whose owner is unknown (`ZITADEL user`, then the start of the id) | none (the subject is shown as it is) |
| `interactive` | the sign-in is a person at a screen who has just proved who they are, not a key or a token a program holds. [Tier 3 operation cards](agents/operations.md) are approved only by such a person (`eap_iam.interactive_person`, the only reader of the flag; a personal API key, a grant token, a run token and a webhook are never one, even when their owner is) | `False` |

Only a principal of kind `user` counts as a person, whatever is declared. The shipped plug-ins:

| Provider | Personal API keys | Connected accounts | Interactive |
|---|---|---|---|
| `zitadel` | yes | yes | yes |
| `localadmin` | yes | yes | yes |
| `cfaccess` | no | no (the subject is an e-mail address) | no |
| `devloopback` | no | no; in dev mode only, through `EXTRA_DEV_BEARER` | yes (the developer is the person) |
| `apikey`, `oauthgrant`, `webhook` | no | no | no |

A membership source may add a `membership_declaration` (`eap_iam.MembershipDeclaration`): `display_name`,
`subject_prefix` (a member id plus it is the member's subject), `about` (a sentence about where members are managed) and
`read_only_note` (why a read-only source's members cannot be changed). Its subjects are `<source name>:<id>`: the
membership sweep and a member's removal rely on that.

`GET /api/v1/iam/capabilities` answers the declared texts, `me.sign_in` (with the two flags) and each provider's
`display_name`, `subject_prefix` and `subject_label`; the Members list answers the source's `subject_prefix`. Studio
shows these and knows no provider by name: the badge and sign-in method, the account links (where Studio signed the
person in), the Members page's texts, the label of an unknown subject and the personal API keys section.

## Configuration

- `EAP_AUTH_MODE` is the master switch: `dev`, `production` or the deprecated alias `api_key`. Unset or anything else
  refuses to start.
- `EAP_IAM_IDENTITY`: ordered, comma-separated identity provider names. First match wins; a credential that a provider
  recognises and finds invalid answers 401 and is never retried by a later provider. A route that accepts only API
  keys skips user providers. An unknown or duplicate name refuses to start.
- `EAP_IAM_POLICY`: exactly one policy engine. `EAP_IAM_MEMBERSHIP`: at most one membership source.
- `dev` defaults to `apikey,devloopback` and `openaccess` when those are installed. `production` needs the lists
  (at least one identity provider and exactly one engine) and refuses a `transitional` engine unless
  `EAP_IAM_ALLOW_TRANSITIONAL=1`. `api_key` means `production` with `apikey` and the transitional engine, serving only
  the AG-UI routes to keys.
- `EAP_IAM_IGNORE_PLUGINS` hides installed plug-ins (the API suite runs with every plug-in absent and the fakes in place
  under `EAP_IAM_TEST_FAKES=1`).

## The built-in admin account (`localadmin`) and the Studio sign-in modes

For a deployment without an identity provider, `eap-iam-localadmin` gives exactly one admin account: first-run setup with
a one-time code from the API log, password sign-in, throttling, sessions and a reset command. It is an identity provider
and a membership source, and it implements `eap_iam.PasswordSignInProvider`, which the routes under
`/api/v1/auth/local` (`routes/local_auth.py`, `services/local_auth.py`) call. Studio has explicit sign-in modes,
`EAP_STUDIO_AUTH=local`, `oidc` (any OpenID Connect provider), `zitadel` (a preset of `oidc`) or `access` (Cloudflare
Access in front, with `cfaccess`); a mode that cannot work shows "No sign-in method is configured". All of it, side by side: [admin-account.md](admin-account.md).

## Production mode

`EAP_AUTH_MODE=production` is the mode of every installation that anyone besides its operator can reach. It needs
`EAP_IAM_IDENTITY` without `devloopback`: the dev bearer has no secret, and nothing about a network should be what keeps
it out. Then:

- **People** sign in through a user identity provider (`zitadel`, `localadmin`, or `cfaccess` behind Cloudflare Access),
  from Studio or with their access token. The management routes, API keys (Settings, API keys) included, take that person,
  and the policy engine decides: with `openfga` only an admin creates, lists and revokes tenant API keys.
- **Programs** use API keys on the routes that accept them (AG-UI, MCP control, OTLP, external access), and webhooks their
  signature. A script that needs a people route sends a signed-in person's access token.
- **The schema and docs pages** (`/openapi.json`, `/docs`, `/redoc`) are served in dev mode only.
- A port-forward to the API is no exception: the loopback page signs in like any other once
  `EAP_STUDIO_LOOPBACK_DEV_BEARER` is removed from the `pydanticos-config` ConfigMap (the shipped ConfigMaps do not set it).
- `EAP_WEBHOOK_PUBLIC=true` and `EAP_EXTERNAL_ACCESS_ENABLED=true` are accepted; both refuse dev mode.
- A `transitional` policy engine (`openaccess`) is refused unless `EAP_IAM_ALLOW_TRANSITIONAL=1`.

No gate in front of the host is required. A proxy that authenticates (Cloudflare Access, an identity-aware proxy) can be
added as an extra layer; the machine paths in [Expose Studio and the API](expose.md) must pass through it.

## The dev bearer

`Authorization: Bearer dev:<tenant>:<user>` is a development credential, accepted in dev mode only and only when the TCP
peer is `127.0.0.1` or `::1` and the request
carries no `Cf-Access-Jwt-Assertion`, `X-Forwarded-For`, `CF-Connecting-IP`, `Forwarded` or `X-Real-IP` header. Run the
API with `--no-proxy-headers` (the image does); the API refuses to start with `FORWARDED_ALLOW_IPS=*`.

Studio gives its loopback page the dev bearer (`EAP_STUDIO_LOOPBACK_DEV_BEARER`) only in dev mode and only when no sign-in
mode is configured: with `EAP_STUDIO_AUTH` set (`local`, `zitadel` or `access`) Studio never publishes it, on any host.

In development, `scripts/dev-up.sh` gives Studio `Bearer dev:acme:alice` for its loopback page
(`EAP_STUDIO_LOOPBACK_DEV_BEARER`) when `EAP_AUTH_MODE` is `dev`, `EAP_STUDIO_AUTH` is not set and `EAP_IAM_IDENTITY`
(if set) lists `devloopback`. Set the variable to another bearer, or to nothing to turn this off.

### Run options that need `edit`

Running a published version needs `run`. These need `edit` on the agent or workflow as well, on every entry point (the
native run, turn, conversation and eval run routes, AG-UI and the MCP control tools), through one check
(`eap_api/services/run_authoring.py`):

| Option | Native REST | AG-UI | Refusal code |
|---|---|---|---|
| the draft | `version: "draft"` (runs, turns, eval runs) | `version: "draft"` | `draft_not_allowed` |
| a model override | `model` | `model` | `model_override_not_allowed` |
| model settings | `model_settings` | `modelSettings` | `model_settings_override_not_allowed` |
| another resource than the caller's own | `resource_id` of a new conversation | `resourceId` | `resource_not_allowed` |

The answer is 403 with `{"detail": [{"loc", "msg", "type": <code>}]}`.

- **The caller's own resource** is their user id; for a personal API key, the owner's id or the key's own default
  (`apikey:<key_id>`). A personal key follows the same rule as its owner, within its scopes. A tenant key may name any
  resource: its server speaks for its end users.
- **API keys on AG-UI** never run the draft or override the model, whatever their rights ([ag-ui.md](ag-ui.md)).
- **The dev bearer** needs no `edit`: only its provider marks its users with `extra[EXTRA_DEV_BEARER]` (`eap_iam`). A
  user of any other provider is a signed-in user; a new identity provider is one unless it sets the marker.
- Studio offers the draft, model, model settings and "Act as user" controls only to someone who may edit the agent.

## The Cloudflare Access JWT (`cfaccess`): single-tenant only

A supported option for a single-tenant installation, with Studio in the `access` mode
([the Studio sign-in modes](admin-account.md#the-studio-sign-in-modes)); the default chain does not list it.
Access has no tenant concept, so `eap-iam-cfaccess` makes every person Access lets
through a user of one tenant (`EAP_CF_ACCESS_TENANT`), named by e-mail. With a second ZITADEL organisation that is a way
into the first tenant, so the plug-in **refuses to start** when `EAP_ZITADEL_ORG_TENANT_MAP` names a tenant other than
`EAP_CF_ACCESS_TENANT` (or cannot be read), or when `EAP_TENANT_REGISTRY=enforce`. The deployed order is
`zitadel,apikey,devloopback`.

For a single-tenant installation that still lists it: it verifies the `Cf-Access-Jwt-Assertion` JWT on every request
(RS256 only, the team JWKS cached with a bounded refresh on an unknown `kid`, `iss`, `aud`, `exp`, `nbf`, a required
`email`) and the principal is `user:<e-mail>`. A request with no such header is left to the next provider; one with an
invalid header answers 401. A bare e-mail header is never read. Settings: `EAP_CF_ACCESS_TEAM_DOMAIN`,
`EAP_CF_ACCESS_AUD`, `EAP_CF_ACCESS_TENANT` (all required when listed). See `plugins/iam-cfaccess/README.md`.

**Removing it** leaves the rights it created under e-mail subjects. With OpenFGA, `python -m eap_iam_openfga.email_subjects`
(dry run; `--apply` deletes) removes every tuple whose subject is an e-mail address, and stops if a resource would be left
without an owner. The backfill and reconcile write e-mail subjects only while `cfaccess` is listed.

## ZITADEL tokens, members and Studio sign-in (`zitadel`)

`eap-iam-zitadel` (an enterprise plug-in, `plugins/iam-zitadel/README.md`) verifies ZITADEL access tokens: a bearer
that is shaped like a JWT is verified on every request (RS256 only, the instance JWKS with a bounded refresh on an
unknown `kid`, `iss` exactly, the project id in `aud`, `exp`, `nbf`) and any failure is a 401 that never falls through to
a later provider; an organisation that is not in `EAP_ZITADEL_ORG_TENANT_MAP` is a 403. The principal's subject is the
stable `zitadel:<sub>` (e-mails change; P2 keys OpenFGA tuples by the subject), its e-mail is a separate attribute
(`principal.extra["email"]`, `me.email` in capabilities), the tenant of its organisation, and its project roles; a
machine user is `kind="service"`. **Only roles granted by the user's own organisation count**: the claim is
`{role: {granting organisation id: domain}}`, and ZITADEL lets one organisation grant a role to another's user, so a
role whose map does not name the token's resource-owner organisation is ignored (one WARNING per subject). The same plug-in is the membership source (`EAP_IAM_MEMBERSHIP=zitadel`):
`GET/POST /api/v1/iam/members`, `PATCH/DELETE /api/v1/iam/members/{id}` list, invite, change a role and remove, admin
only, with the change made in ZITADEL; the last admin can never be demoted or removed. That check reads and then
writes in the identity provider, so the API makes one member change per tenant at a time across all its replicas
(`eap_api.services.member_lock`, a Postgres advisory lock): a change waits up to 30 seconds for the one before it
(then 503 `members_busy`), may take up to 60 seconds (then 503 `members_write_timeout`: reload the list before trying
again), and is not made at all when the lock cannot be taken (503 `members_lock_unavailable`). A change made in the
identity provider's own console is outside this lock.

The identity provider's member list can lag behind its writes (ZITADEL's grant search: measured up to about a minute),
so serialising is not enough. Before a demotion or removal the API records the member (`member_admin_removals`), and
the change is allowed only when the list shows another admin who has not been recorded in the last 10 minutes; else 409
`last_admin`. Making someone an admin again through the platform forgets the record at once. So, for up to 10 minutes,
an admin restored in the provider's console does not count, and a newly promoted admin counts only once the list shows
them. Without the record nothing is taken away (503 `members_state_unavailable`). A lag beyond 10 minutes is not
covered. Where the platform's machine
user may grant roles but not create users (the operator organisation), the list answers `can_create_users: false`, an
invitation of an address with no account is 409
`no_user_creation`, and Studio says to create the person in the ZITADEL console first. The capabilities answer lists the
membership source only when it is configured (the machine user's key), and Studio shows the Members tab only then.
Studio signs in with OIDC code + PKCE when `EAP_STUDIO_AUTH=zitadel` (the modes, and the generic `oidc` mode this
presets: [admin-account.md](admin-account.md); tokens in memory only, one silent
renew on a 401, then the login). Roles are recorded but not enforced until a policy engine replaces `openaccess`.
Setup is in `plugins/iam-zitadel/README.md`.

**Which grants and users carry roles.** The membership source answers a role only from an **active** grant of an
**active** user of the tenant's organisation. An inactive grant, a user who is deactivated, locked, suspended, deleted
or not yet initialised, a user of another organisation and a state the plug-in does not know carry none, everywhere
the source is asked: personal API keys (within their 60 second cache), the Architect's runs,
[run subscriptions](agents/run-subscriptions.md#permissions) and the member list. Such a member stays listed with no
role and status `inactive` (`invited` for a user not yet initialised) so that an admin can remove it, and does not
count for the last-admin check. Changing its role does not reactivate it: do that in ZITADEL. A locked account (too
many wrong passwords, if the lockout policy is on) carries no role until it is unlocked, which, for instance, disables
the run subscriptions it created at their next delivery. The states come from a user search beside the grant search (the
machine user needs to read the organisation's users); when either fails, nothing is answered.

A request signed with a ZITADEL **access token** takes its roles from the token's claim, which the plug-in verifies
without asking ZITADEL (the capabilities answer shows these). ZITADEL leaves an inactive grant out of new tokens and
issues none to a deactivated user; a token issued before stays valid until it expires.

### Sign in with Google

People of one organisation can sign in to ZITADEL with a Google account. This is configuration in Google and in ZITADEL:
the platform's token verification does not change.

1. **Google.** In the Google Cloud console, create an OAuth client of type **Web application** with the authorized
   redirect URI `https://<zitadel host>/ui/login/login/externalidp/callback`. The consent screen's audience decides which
   Google accounts can use it: choose an internal audience where only your Google Workspace should.
2. **Identity provider.** In the ZITADEL console, in the organisation (not the instance), add a **Google** identity
   provider with that client ID and secret, and the scopes `openid`, `profile` and `email`. Enter the secret only there.
   Allow **automatic creation** and **account linking**, and determine existing accounts **by e-mail**, so that a person
   who already has an account is offered that account instead of getting a second one.
3. **Login policy.** In the organisation's own login policy (create it if the organisation inherits the instance
   default), allow external identity providers and activate the Google provider. Keep it on the organisation: the
   instance default may have external identity providers switched off.
4. **Roles.** A Google sign-in creates or links an account; it grants nothing. The project checks roles, so a person
   without one cannot sign in to its applications. After their first attempt, an admin adds them in **Members** with
   their e-mail address and a role (the list can lag by about a minute). A person who already has a role keeps it when
   their account is linked.

ZITADEL calls Google itself, so its pods need outbound HTTPS. In the `iam` namespace, which denies egress by default,
`zitadel-egress-identity-providers` (`deploy/k8s/iam/networkpolicy.yaml`) opens TCP 443 to public addresses for the
ZITADEL pods only; private, cluster, link-local, loopback and VM ranges stay closed. Without it the sign-in fails with
"OpenID Provider Configuration Discovery has failed" (connection refused).

### The Bot API server

A separate server application (the "Bot API server") signs people in through ZITADEL and calls the platform API with
each user's own access token. Nothing in token verification changes: the project id is already the required audience,
and the roles and the organisation come from the same claims as for Studio.

**The application (`--bot-app`, only on request).**

```sh
python -m eap_iam_zitadel.bootstrap --bot-app --bot-url https://<bot host> --key-file <machine-key.json> --dry-run
python -m eap_iam_zitadel.bootstrap --bot-app --bot-url https://<bot host> --key-file <machine-key.json> \
  --bot-secret-file <a new file outside the checkout>
```

It creates, or repairs to match, the application `Durable Bot API` in the project `durable`: a **web** application,
authorization code with a client secret (`client_secret_basic`), JWT access tokens with the role assertion, and the
refresh token grant. The server must also send PKCE (`S256`): ZITADEL verifies it when the authorization request carries
a challenge, but does not require one from a client that has a secret.

| Setting | Value |
|---|---|
| Redirect URIs | `<bot url>/auth/callback` and `http://127.0.0.1:13100/auth/callback` (development; `--bot-loopback-url`) |
| Post-logout URIs | `<bot url>/` and `http://127.0.0.1:13100/` |
| Dev mode | on, as for Studio: ZITADEL accepts the `http://` loopback redirect of a web application only then. In dev mode ZITADEL also reads `*` in a redirect URI as a wildcard, so the bootstrap refuses one |
| Scopes the server asks for | `openid email profile offline_access urn:zitadel:iam:org:project:id:<project id>:aud urn:zitadel:iam:org:projects:roles urn:zitadel:iam:user:resourceowner` (the bootstrap prints them with the id filled in) |

**The client secret** is never printed or logged. ZITADEL issues it when the application is created (or with
`--rotate-bot-secret`), and the bootstrap writes it to the file `--bot-secret-file` names: a new file, mode 0600; an
existing one is refused before anything is called, and no file is left when no secret was issued. The operator stores it
in the secret store the Bot API server's deployment reads, then deletes the file. This repository's deploy neither stores
nor syncs it. If it is lost, rotate.

**Refresh tokens.** ZITADEL rotates them itself: each use answers a new one and the old one stops working, so the server
stores the new token before it relies on the answer. Their lifetimes are a setting of the ZITADEL **instance**, shared by
every application. `--bot-app` makes the idle lifetime (and the absolute lifetime, which bounds it) at least 30 days: it
raises a shorter value and never lowers one. ZITADEL's defaults are 30 days idle and 90 days absolute, so on an
unchanged instance nothing is written and a user signs in again after 90 days. Reading and writing the setting needs a
key with instance rights (`IAM_OWNER`).

A run without `--bot-app` neither reads nor writes the application or the instance setting; an existing application is
kept.

### Subjects in recorded data (legacy mapping)

`created_by`, `published_by`, `decided_by` and `audit_log.actor_subject` record the principal's subject. Rows written
through `cfaccess` (and before) hold the **e-mail**; rows written through `zitadel` hold **`zitadel:<sub>`**. They are
not rewritten and the two forms of one person are not merged in the data. Audit rows from a ZITADEL actor also carry
`detail.actor_email` (the e-mail at that time), and Studio shows an e-mail for both forms: the audit view reads
`actor_email`, the Members list introduces user ids, and the caller's own capabilities introduce the caller; an id none of
these knows (an approver who has left, read by a non-admin) shows as `ZITADEL user <first 8 characters>…`. For P2 the
OpenFGA backfill gives the owner's account both subjects (`zitadel:<sub>` and the legacy e-mail) so old rows keep their
owner.

## Per-resource authorisation in the services (P2b wave 1)

A resource service is built per request with an `Access` (`eap_api/services/access.py`: the caller's core principal plus
`AuthzService`). It calls `require(action, kind, id)` before it acts: **404** (the unknown-resource body) when the caller
may not read the resource, **403** `forbidden` when it can read but not act, **503** when the engine cannot answer.
Lists call `filter_ids` once (a restricted list is a SQL `id IN (...)` through the store); creates register the resource
(tenant link + owner) after the commit and before the response. `Access` is `None` for internal callers (a script, the
Architect's drafter runs); the HTTP, MCP and AG-UI entry points always pass one. MCP tools get theirs from `call_service`.

| Endpoint | Action on |
|---|---|
| `POST /agents`, `POST /workflows` | `create` (tenant); registered |
| `GET /agents`, `/workflows` | `read` list filter |
| `GET` an agent / workflow, its versions, compare | `read` |
| `PATCH` an agent / workflow draft | `edit` |
| publish a version, restore a version | `publish`; a workflow publish with [`publish_agents`](workflows/authoring.md#publishing-with-draft-agents) (also on the Architect's page and its publish card, and an agent's [`workflows__publish`](agents/supervision.md#publishing-the-workflows-draft-agents)) needs `publish` on each agent it publishes too |
| `GET /workflows/{id}/publish-check` | `publish` |
| archive, unarchive | `archive` |
| `POST /agents/{id}/runs`, conversations and turns, AG-UI run | `run` on the agent |
| `POST /workflows/{id}/runs` (also rerun), AG-UI run | `run` on the workflow |
| a run, turn, new conversation or eval run with the draft, a model or model settings override, or another resource | also `edit` on the agent or workflow ([Run options that need `edit`](#run-options-that-need-edit)) |
| publish, restore, publish approval or draft run of an agent with [workflow tools](agents/workflow-tools.md) | `run` on each referenced workflow |
| `GET /runs`, a run, its events, stream | `read` on the run's agent or workflow (list: two filters) |
| `POST /runs/{id}/cancel` | `run` on the run's workflow or agent (a tool run: `run` on the tenant; an Architect viewer: their own conversations) |
| approve / reject / resume a step, approve / deny a tool call | `approve` on the run's workflow, else its agent |
| `GET /approvals`, one approval | `read` on the approval's workflow, else its agent |
| `POST /workflows/{id}/schedules` | `run` on the workflow, `create` schedule; registered |
| schedule list / get / `PATCH` / `DELETE` | `read` (filter) / `read` / `edit` / `archive` (unregistered) |

### Who links a new resource

A resource without its tuple `tenant:<T> tenant <kind>:<T>/<id>` is invisible to everyone, a tenant admin included (an
admin's list is unfiltered and names it, but opening it, publishing it or approving its publish card answers 404).
Three things see to it that every row has its link:

1. **The application registers what it creates**, after the commit and before it answers (the table below). This is the
   only place an owner is written.
2. **The database records every row, and a tick delivers it** ([The link outbox](#the-link-outbox)): whatever inserted
   the row, its link arrives within seconds, and a hard delete removes the resource's tuples.
3. **The hourly link reconcile** adds whatever is still missing ([Reconcile and backfill](#reconcile-and-backfill)). With
   the outbox it should find nothing.

The paths that register at once:

| Created by | Owner |
|---|---|
| an API or MCP control create (the table above and wave 2's), the Architect's page, templates, imports, installs, a Bot's `workflows.manage` | the caller (a run: the person it acts for; a personal key or its run: the key's owner; a tenant key: the key) |
| the Architect in a chat run, hand-off drafts included (worker: `architect.save_agent`, `architect.save_workflow`, a schedule made by `architect.set_workflow_schedule`) | the same rule, from the actor recorded on the run; a service, schedule or unrecorded run owns nothing. A save that updates a draft adds only the link |
| a personal API key (`POST /iam/me/api-keys`) | its person |
| the built-in agents the platform seeds (first use, and the reconcile of seeds at API start) | nobody |

For the worker, the personal keys and the seeds a registration that fails (one retry) is logged and the resource stays;
the outbox tick adds the link. It does not add an owner.

### The link outbox

Triggers on the tables of the linked kinds (agents, workflows, knowledge bases, secrets (by name), schedules, MCP
servers, API keys) write a row to `authz_link_outbox` in the transaction that inserts or deletes the resource: `link`
for an insert, `unlink` for a delete, both for an update that changes a row's tenant or id (no application code does
that). It holds for the API, the worker, seeds, imports and plain SQL alike; a rolled-back insert leaves no row.
Archiving and revoking are not deletes: those tuples stay.

The worker's DBOS schedule `eap.iam_link_outbox` (`EAP_IAM_LINK_OUTBOX_TICK`, a cron with seconds first, default
`*/5 * * * * *`; `off` turns delivery off and the rows wait; applied by the current-version worker) claims due rows with
a lease, calls the policy engine with no transaction open, and removes what was delivered:

- `link` writes the tenant link only, never an owner;
- `unlink` removes every tuple of the object (links, owners, grants);
- the rows of one resource go in order, so an insert followed by a delete ends unlinked. Both calls are idempotent;
- a failed row stays and is tried again (5 s, doubling to 10 minutes); the log names the operation, tenant, kind and the
  engine's call and status. `attempts` and `last_error_code` on the row say the same;
- a row the engine cannot hold at all (an id with a character OpenFGA refuses) is logged and dropped;
- under a policy that keeps no links (`openaccess`) rows are removed without a call, so the table does not grow.

When the API deletes a resource and its own removal of the tuples succeeds, it also removes the rows recorded for that
resource: a secret made again under the same name keeps its new owner. When the removal fails, the rows stay and the
tick removes the tuples.

**Not covered:** owners and grants are written by the application only (they are decisions an admin may revoke), so a
resource made by plain SQL, or whose registration failed, has no owner. `TRUNCATE` fires no trigger. A resource deleted
and made again under the same id by something other than the API (SQL) has its tuples removed and its tenant link
written again. Rows written before the migration have no outbox row; the reconcile covers them.

A run is checked through its parent (the model's `run` type inherits `can_read`, `can_approve` and `can_cancel` from its
agent or workflow), so no tuple is written per run.

## Per-resource authorisation, wave 2 (P2b)

The remaining services take the same `Access` and follow the same rules (404 unreadable, 403 readable but not allowed, one
engine call for a list, register on create and unregister on delete, 503 when the engine cannot answer). A document, source
or sync is checked through its knowledge base, a suite or eval run through the agent or workflow it targets, a trace, span or
log through the run it belongs to, so no tuple is written for them.

| Domain | Endpoints | Action on |
|---|---|---|
| Knowledge bases | `POST /knowledge-bases`; list; get, documents (list / get) and sources (list / get / syncs) | `create` (tenant, registered); `read` list filter; `read` |
| | `PATCH` a base, put / delete / re-ingest / re-extract a document, reindex, sources (create / patch / sync) | `edit` |
| | the search tester (`POST .../search`, a `knowledge.search` run) | `run` |
| | `DELETE` a base | `archive` (unregistered) |
| Shared memory stores | create; list; get, records (list / get); patch, forget a record; archive | `create` (tenant, registered); `read` list filter; `read`; `edit`; `archive` (the tuples stay: the records stay readable) |
| Secrets (named, not numbered) | list, put a new one; put an existing one; delete | `read` filter; `create` (admin, registered); `edit`; `archive` (unregistered) |
| MCP servers | create, install from the catalog; list, get, runtime state; patch, runtime start / stop / restart / logs, test; delete; call a tool | `create` (admin, registered); `read`; `edit`; `archive`; `run` (new in the model) |
| [Connections](connections.md) | list, get, services; create, patch, delete, test, check | tenant `read`; tenant `manage_connections` (admin) |
| MCP catalog, tool registry, processor catalog and tester, embedding models, source adapters | read | tenant `read`; a direct tool run is tenant `run` (editors) |
| Attachments | upload, discard; download | tenant `write` (editors, new); tenant `read` |
| Memory, feedback on a message | read; change notes and observations; resource notes, forget a resource of one agent | `read`, `run`, `edit` on the conversation's agent; forgetting across every agent is tenant `manage_settings` |
| Evals | suites, cases, eval runs, compare | `read` / `edit` / `run` on the target agent or workflow; the tenant overviews are filtered to the readable targets (two engine calls) |
| Scorers, scorer suggestions | library; attach; score a run; suggest rules | tenant `read` / `write`; `edit` on the agent; `run` on the run's agent or workflow; `edit` on the target |
| Traces, spans, runs histogram, processor results | read, feedback | `read` on the run's agent or workflow (a list is restricted in SQL); external (OTLP) traces: tenant `read` |
| Metrics, logs | one agent's or one run's; tenant-wide | `read` on the agent or run; tenant `read_telemetry` (admin, new) |
| Tenant API keys | create; list; revoke | `create` (admin, registered); `read` list filter (owner or admin); `revoke` |
| Personal API keys | create, list, revoke | the caller must be a member (tenant `read`), else 403 `not_a_member`; they stay person-only and own-keys-only |
| OTLP ingest | `POST /otlp/v1/traces` | an API key's `otlp` scope; a person (signed in, the dev bearer in dev mode, or the owner of a personal key) needs tenant `otlp` (admin, new) |
| Workflow explanations | read, generate | `read` on the workflow (the matrix has no separate right; generation costs one model call) |
| Architect | state, options; draft; save; seed; set the model | tenant `read`; `create` agent / workflow; `create` (new, registered) or `edit` (existing) and `publish` when publishing; `create` agent; tenant `manage_settings` |
| AG-UI | resume decisions (approve / reject) | the rules of every approval ([Approvals](#approvals)), on top of `run`; attachments: tenant `write` / `read` |

**The Architect acts for a person.** The run token carries no claim; the API reads who started the Architect's run from the
run itself (`principal`, `on_behalf_of`, recorded when the turn started), so the token cannot be made to name someone else,
and asks the membership source for that person's current roles (cached 60 seconds; no source, no answer or no recorded
person: no roles, so `openfga` grants nothing by role). Every run a request starts records that actor, conversation turns
included. The
MCP-control principal of an Architect run is `kind="run"` with `on_behalf_of` set to that person, the engine decides for that
person, and a tool that changes things (`manage`) is refused for a turn whose person cannot `write` (a viewer's Architect gets the
read tools only; the next section). `grant_use` on the refs of a published spec is P3.

### Viewers and the Architect

A tenant `viewer` has no `run` on any agent. One narrow exception, in the service layer
(`services/converse.py`; the OpenFGA model is unchanged, so there is nothing to bootstrap or backfill):

| | Viewer of the built-in Architect |
|---|---|
| Start a conversation, send a turn (`POST .../agents/{id}/conversations`, `POST /conversations/{id}/runs`, `POST /ag-ui/agents/{id}`) | allowed, needing `read` on the tenant and on the agent, in conversations whose every turn they started |
| A turn in a conversation someone else wrote in (they still read it) | 403: their text must not enter a thread whose next turn runs with someone else's write tools |
| Any other `run`: a run outside a conversation, rename, clone or delete a conversation, stop a run, notes and memory, eval runs | 403 as before |
| The Architect's helpers (drafters, scorer suggester, workflow explainer) and every other agent | 403 as before |
| Approve or reject a tool call | 403 as before |
| Attach a file | 403 as before (tenant `write`) |

It applies to people only: an API key, a service and a run are decided as before.

**The turn is read-only, decided by the same rights.** A run a person starts records their roles (`runs.actor_roles`;
child runs copy them). At the start of a run of the Architect the worker asks the policy engine whether that person may
`write` the tenant (the question the control endpoint asks of the run token); if not, or if the engine cannot answer:

- the tool list is an allowlist: the `platform.*` reads, `architect.list_*` and `architect.get_*`
  (`ARCHITECT_READ_TOOL_IDS`), the `read` control tools and knowledge retrieval. No draft, publish, restore, archive,
  schedule or eval write tool, no `manage` control tool, MCP server tool, agent tool, client tool, `secrets.request` or
  other tool an editor added to the Architect, and no memory-note tool;
- a write tool called anyway is unknown to the run; the tool bodies and the control bridge refuse (`read_only`), and the
  control endpoint refuses `manage` for the run token;
- the instructions say the person is read-only, so the Architect explains and asks them to turn to an editor.

An editor's or admin's turn is unchanged, in a conversation a viewer started too. The roles are those held when the turn
started; the control endpoint also checks the current ones. Under `openaccess` every person may write, so nothing is
read-only. The worker needs the same `EAP_IAM_POLICY` and OpenFGA settings as the API (it already has them for grants).

**No request path without an Access.** `apps/api/api_tests/test_iam_access_guard.py` walks the dependency tree of every route
and proves each per-resource service is built with an `Access`; every AG-UI handler asks `require_access`; every MCP control tool
builds its services through `call_service`, which binds the caller's access. A service that is not per-resource must be listed
there with its reason (the list is eight lines long).

Left for later: the capability registry's dynamic entries (`EntryPolicy`), a per-run actor check for tool and
knowledge-base runs in lists, and the access check for the personal keys' scopes (still the owner's roles).

### Agents that manage workflows

A run of an agent with the `workflows.manage` tool calls `/api/v1/agent-workflows` with a run token
([Supervision](agents/supervision.md#who-the-tools-act-as)). The identity plug-in answers it for that route only (action
`agent.workflows`; the `operations.propose` tool's `/api/v1/agent-operations` route is answered as `agent.operations`, and the change a card asks for is made in the approver's own request, [as them](agents/operations.md#the-card-and-its-approval)); the MCP control endpoint keeps accepting run tokens of the built-in Architect alone. A run a key
started acts with that key's rights ([API keys in the policy path](#api-keys-in-the-policy-path)); any other acts for
the person who started the run at the top of its chain, with their current roles. Every operation is then decided by the
same rules as a call of that key or person. A run nobody started may only read, and an eval changes nothing. The
approvals these tools ask for are decided like every other ([Approvals](#approvals)).

### Agents that propose operations as cards

A run of an agent whose spec lists `operations.propose` calls `/api/v1/agent-operations` (`find`, `assess`, `result`) with
a run token. The identity plug-in answers it for that route only (action `agent.operations`), and only for a run of an
agent that lists the tool. Who the run acts for is decided in one place (`services/agent_run_access.py`, shared with the
`agent-workflows` routes), so the same rules hold: a run a key started acts with that key's rights and needs the
`manage` scope, any other acts for the person who started the run at the top of its chain, a run nobody started proposes
nothing, and an eval run proposes nothing. Proposing changes nothing: the platform writes a card from facts it reads
with the proposer's rights, and the change is made later by an approver, in the approver's own request, with the
approver's rights.

## The Access tab and explain

**API** (`routes/resource_access.py`; `kind` is `agent`, `workflow`, `knowledge_base`, `memory_store`, `secret` (id: its
name) or `mcp_server`):

| Endpoint | Who | What |
|---|---|---|
| `GET /api/v1/iam/access/{kind}/{id}` | whoever may read the resource (404 otherwise) | `supported`, `can_manage`, the model's `relations` for the kind with the roles that may hold each, the `grants` (`relation`, `subject_type` `user` / `role`, `subject`) and, for a secret or server, `used_by` (the agents and workflows granted it, those the caller may read) |
| `POST .../grants` `{relation, member_id}` or `{relation, role}` | an admin, a person | grant to a member of the tenant (checked against the membership source) or to a role; idempotent; 422 for what the model cannot hold or an unknown member |
| `DELETE .../grants?relation=&subject_type=&subject=` | an admin, a person | remove a grant as the list names it (also one of a person who has left) |
| `GET /api/v1/iam/explain?kind=&id=&action=` (repeat `action`; no `id`: create, or `kind=tenant`) | the caller, about themselves | per action `allowed`, a `reason` (`allowed`, `not_a_member`, `no_permission`, `engine_unavailable`) and `needed` (the roles and grants the model accepts); never who else holds anything, and the same answer for a resource that is not there |

Relations are exactly the model's: `owner` everywhere (people only); `editor`, `runner`, `approver`, `viewer` on agents and
workflows; `editor`, `runner`, `viewer` on knowledge bases; `editor`, `viewer` on memory stores; secrets and MCP servers have `owner` only (what agents may use is
the separate grant below). `editor`, `runner`, `approver` and `viewer` also take a **role**: the tuple
`tenant:<T>#editor runner workflow:<T>/<id>` reaches everyone with that role *or a higher one*, on that resource only.
Grants only add rights. The API lets admins change them (the model's `can_manage_access` also names owners; the API is
stricter). Every change writes an audit row (`grant_access`, `revoke_access`; `detail.name` =
`<relation> <user|role>:<subject>`). With `openaccess` the list says `supported: false` and a write answers 503
`grants_unavailable`.

A 403 from the policy engine carries `refused: {action, kind, id}` (the caller's own request) beside its usual body.

**Studio**, only when the capabilities answer has the `grants` / `explain` features (hidden under `openaccess`): an
**Access** tab on agents, workflows, knowledge bases and MCP servers and, for an admin, an Access button on each secret
(admins edit, everyone else reads); the owner and, for actions the caller is refused, "why can't I?" with what to ask an
admin for. Lists show an owner only where the API already returns one (API keys).

**What Studio offers.** A control the caller cannot use is not shown: create buttons (and their `c` shortcut and palette
command), edit, save, publish, restore, archive and delete, secret, MCP server, source connection and API key changes,
approve and deny, schedules, eval and scorer changes, run and Playground controls (a read-only note replaces the chat
composer), and the Audit and Members tabs. Studio asks `GET /api/v1/iam/explain` about the caller (`lib/permissions.tsx`),
so no role name is decided in the browser; nothing is offered while the answer is loading. When it cannot be read, or
the engine cannot explain (`openaccess`), the control is offered and the server refuses. The one exception is the
built-in Architect's chat, which Studio never closes to a signed-in person (the server limits a viewer to read tools).

**Refusals.** A 403 with `refused` reads as a sentence everywhere (`lib/access.ts`), for example "Your role (viewer)
can't run this agent. Ask an admin for the editor role or a runner grant on it."; the dismissible notice says the same,
also while the engine cannot answer.

## OpenFGA (`openfga`)

`eap-iam-openfga` (`plugins/iam-openfga`, an enterprise plug-in) is the target policy engine (design 5.4 to 5.6).
**It is not selected by default:** `EAP_IAM_POLICY` stays `openaccess` (every signed-in user is an admin; a trial only)
until you run your own OpenFGA and follow [Switching to OpenFGA](#switching-to-openfga) below.
P2b wired `require`, `filter_ids` and register / unregister into every resource service (waves 1 and 2, above);
P2c deploys the `EAP_OPENFGA_*` settings to the API and the worker. The plug-in is installed in their image, so
`EAP_IAM_POLICY=openfga` is accepted once the store id is set.

**The model** is `plugins/iam-openfga/model/durable.fga`, tested by `durable.fga.yaml` (the section 2.2 matrix, a runner
grant on one workflow, an approver grant, agent-bound grants (`granted_to` / `can_use_as_agent`, see "Agent and workflow grants"), a run inheriting `can_approve`, tenant
isolation, list-objects). Run it with `fga model test --tests plugins/iam-openfga/model/durable.fga.yaml`; CI's
`deploy-checks` job does, with the CLI pinned in `ci.yml` (`FGA_CLI_VERSION`, installed by `go install`, which the Go checksum
database verifies). Differences from the design's DSL, all additive: the `tenant` type has `can_read`, `can_create_<kind>`
(editors for agents, workflows, knowledge bases, schedules; admins for secrets, MCP servers and API keys),
`can_manage_members`, `can_read_audit` and `can_manage_settings`, because those matrix rows are about a resource that does
not exist yet; wave 2 adds the tenant relations `can_write` and `can_run` (editors: attachments, the scorer library and direct
tool runs), `can_manage_connections`, `can_read_telemetry` and `can_otlp` (admins: source connections, tenant-wide metrics and
logs, OTLP ingest by a person) and `can_run` on an MCP server (owner, or editors: calling a tool); and an `approver` grant also gives `read` (the table in 2.3 says so). Object ids carry the tenant:
`agent:<tenant>/<id>`, so a secret or MCP server named the same in two tenants never shares a tuple, and a list answer is
filtered by the tenant prefix as a second line of defence. A secret is identified by its name, everything else by its id.

**Who is asked.** Tenant roles (`admin`, `editor`, `viewer`) travel with every request as contextual tuples
(`user:<encoded subject> editor tenant:<T>`), so a role change needs no sync and nothing about a role is stored. The OpenFGA user is
the principal's `subject` (`zitadel:<sub>`). An API key, and a run a key started, are decided by
[the key rules](#api-keys-in-the-policy-path); any other `run` principal is checked as the principal it acts `on_behalf_of`. The action is the verb (`publish`
or `agent.publish`) and answers the model relation `can_<verb>`; an action or kind the model does not have is **denied
without a call**, as is a resource of another tenant. A collection (`id` None) answers only `create`, against the tenant.

### Ids in OpenFGA

OpenFGA allows one `:` in `type:id`, and platform subjects have their own (`zitadel:<sub>`, `apikey:<id>`, `run:<id>`).
The plug-in therefore percent-encodes **every subject id and resource id**: `%` becomes `%25`, then `:` becomes `%3A`;
nothing else changes. `zitadel:123` is the user `user:zitadel%3A123`; the secret `vault:crm` of tenant `studio` is
`secret:studio/vault%3Acrm`; an e-mail or a UUID reads as it is. `eap_iam_openfga.names` is the only place that builds
a ref from a platform id or reads one back, so the API, Studio, the Access tab, explain and the audit log only ever see
platform ids. Use the encoded form when you query OpenFGA by hand (the `fga` CLI, the HTTP API).

- A stored id the encoding cannot have produced (a lower-case `%3a`, another `%` sequence) matches nothing the platform
  asks about and is left out of lists.
- Refused before any call (`GrantError` for a write, a deny without a call for a decision, "rows skipped" in a
  reconcile): an empty id; whitespace, a control character, `#` (a userset) or `*` (a wildcard); and a ref over the
  server's limits once encoded: **512 bytes for a user** (`user:` included), **256 characters for an object**
  (`<kind>:<tenant>/` included). An agent or workflow also stands as a user (run links, agent-bound grants) and must
  fit both.
- A tenant id is not encoded: it may hold neither `:` nor `/`.

**Cost.** `check`: one call. `check_many`: one BatchCheck (OpenFGA's limit is 50 checks per request); above that, one
ListObjects. `filter_ids`: one Check (is the caller a tenant admin: then `All`) plus one ListObjects. Nothing is cached
across requests, so a revoked right stops at once. When ListObjects returns as many objects as the configured limit it may
be truncated: the plug-in logs a warning and, if the caller passed `candidate_ids` (the page), answers exactly with
BatchChecks of the page. Without candidates it returns the part it got, which can hide rows but never shows one (the design's
"All plus a per-page check" needs a third filter result in core; that is P2b's to add if a list really exceeds the limit).

**Failure behaviour.** Fail closed. Any engine failure (unreachable, timeout, 4xx or 5xx, an answer that is not JSON, a
batch item with no decision) raises `eap_iam.PolicyUnavailable`, which the entry point answers as **503**; nothing is
allowed and nothing is cached. The message names the call and the HTTP status (and OpenFGA's error code when it is a plain
identifier), never a response body, a tuple or the preshared key. A run that already started continues on its stored
permission set (the engine is not on the tool-call path). A grant the model cannot hold (`granted_to` through the Access tab's grants, a relation the kind
lacks, a wildcard subject) is a `GrantError` and writes nothing.

### Settings

| Variable | Meaning |
|---|---|
| `EAP_OPENFGA_URL` | the server, e.g. `http://openfga.iam.svc.cluster.local:8080` (required) |
| `EAP_OPENFGA_STORE_ID` | the store (required; printed by the bootstrap) |
| `EAP_OPENFGA_MODEL_ID` | pin the model (optional; without it the store's latest is used; pin it in production) |
| `EAP_OPENFGA_PRESHARED_KEY` | the preshared key (falls back to `OPENFGA_PRESHARED_KEY`, the deploy Secret's field); a header, never logged |
| `EAP_OPENFGA_TIMEOUT_SECONDS` | per request, default 3 |
| `EAP_OPENFGA_LIST_LIMIT` | what ListObjects may return, default 1000 (the server's `OPENFGA_LIST_OBJECTS_MAX_RESULTS`); keep them equal |
| `EAP_OPENFGA_BATCH_SIZE` | checks per BatchCheck, default 50, at most 100 (the server's limit) |

Selecting `openfga` without the URL and the store id refuses to start.

### Bootstrap

`python -m eap_iam_openfga.bootstrap [--url URL] [--store-name durable | --store-id ID] [--model-file F] [--key-file F] [--dry-run]`
finds the store by name (or creates it), writes the model **only when it changed** (compared on meaning, not bytes), and
prints the store id and model id, which are not secrets, as the two settings to deploy. A second run changes nothing; two
stores with one name stop the run (pass `--store-id`). `--dry-run` reads and plans and writes nothing, not even the store.
The model is transformed by the plug-in's own DSL reader (`eap_iam_openfga.dsl`, the subset the model uses; CI checks it
against `fga model transform`), so the API image needs no CLI.

### Reconcile and backfill

Both compute what the platform's data implies, read through `eap_run_store.iam_catalog.RunStoreCatalog` (read only, no SQL in
the plug-in), diff it against OpenFGA's tuples and, **only with `--apply`**, write the difference. They are idempotent and
print a summary of counts by tuple type (`link:agent`, `owner:secret`), never an id or a subject.

- `python -m eap_iam_openfga.reconcile [--tenant T] [--apply] [--prune]` repairs the **links** `tenant:<T> tenant <kind>:<T>/<id>`
  (a resource without its link is invisible: fail closed). It never adds owners, never touches a grant (`runner`,
  `approver`, `editor`, `granted_to`, `legacy_usable_by`) and never re-adds an owner an admin revoked. `--prune` (with `--apply`) deletes the
  tuples of objects the catalog no longer lists. Runs are not in the catalog; they are registered when they start.
- `python -m eap_iam_openfga.backfill [--tenant T] [--owner SUBJECT]... [--owner-email E]... [--apply]` is the one-off for tenant
  `studio`: the links, plus `owner` on every resource for each owner account, plus the creator recorded on the row when it
  is a real principal (an e-mail or `zitadel:<sub>`). Legacy creators (`operator`, `studio:operator`, `dev:<user>`) never become
  principals; the summary counts them. `--owner-email` resolves an account through `EAP_IAM_MEMBERSHIP` to **both** of its
  subjects (`zitadel:<id>` and the e-mail), as "Subjects in recorded data" asks.

**Scheduled link reconcile.** The worker runs the additive reconcile (never `--prune`) for every tenant once at start and
hourly (the DBOS schedule `eap.iam_link_reconcile`, applied by the current-version worker;
`EAP_IAM_LINK_RECONCILE_SCHEDULE`, a cron with seconds first, default `0 40 * * * *`, `off` turns it off). A Postgres
advisory lock keeps two passes from running at once. Under a policy that keeps no links (`openaccess`) the schedule is
not applied. It is the backstop behind [the link outbox](#the-link-outbox): a pass that added something logs a warning
with counts by tenant and kind, never an id, and repeated warnings mean the outbox is not being delivered (`off`, or
rows that keep failing). An engine that cannot be reached fails that pass only; the next one tries again.
Owners, grants and pruning stay manual.

Both read `EAP_DATABASE_URL` (the same read role the API uses) and the `EAP_OPENFGA_*` settings. Tenant roles are not
backfilled: they are contextual (a stored role could outlive its removal in ZITADEL). The plug-in owns no platform table, so it
has no Alembic branch; tuples live in OpenFGA's own database (backed up nightly).

### Tests

`uv run pytest -p no:eap_db -q plugins/iam-openfga` runs the unit tests (a fake server over `httpx2.MockTransport`: check, batch,
list, the over-limit fallback, fail-closed, no secret in an error, the id encoding, the reconcile diff, bootstrap
idempotency, the DSL). The
integration tests (`test_integration.py`: the matrix with contextual roles, grants, ListObjects and BatchCheck, the reconcile,
the bootstrap, all against the pinned server image) are skipped unless `EAP_TEST_OPENFGA_URL` points at a server or
`EAP_TEST_OPENFGA_DOCKER=1` lets the test start a throw-away container (memory datastore, removed afterwards). The Access
tab's API against a real server (`apps/api/api_tests/test_iam_access_openfga_real.py`, which also needs Postgres) is
switched on the same way. This repository's CI sets neither; a skipped run is not a pass.

## Switching to OpenFGA

For the operator. Do the steps in order and stop at the first one that does not give the stated result. Nothing before
step 5 changes who may do what. Commands run in the API pod, which already has `EAP_DATABASE_URL` and every
`EAP_OPENFGA_*` setting; `K` below is `kubectl --context <your cluster context>`. "Deploy" means your normal
`deploy/scripts/up.sh` run (with the secrets input you always use): it restarts the API and the worker, which is when a
changed ConfigMap value takes effect.

### What changes at the switch

- Every request of a person is decided by OpenFGA from their ZITADEL roles (`admin`, `editor`, `viewer`) plus per-resource
  grants. **A caller without a role and without a grant sees nothing.** That includes the dev bearer of a dev-mode
  installation, which carries no role: sign in through ZITADEL, or use an API key (keys keep their scopes and
  allowlists, unchanged).
- Creating secrets, MCP servers and tenant API keys, approving, and managing members become admin only. Studio shows the
  Access tabs and "why can't I?" ("The Access tab and explain"); the Architect acts with its person's current roles.
- The API fails closed: while OpenFGA cannot answer, requests answer 503.
- From the switch until the grants backfill (step 8), publishing a version that uses an MCP server or a `secret:` reference
  needs an admin, because nothing is granted yet. Runs are not gated until step 9.

### 0. Preconditions

1. OpenFGA runs and both sides hold the same preshared key (field names only, never a value):

   ```sh
   K -n iam get deploy openfga                                   # READY 1/1
   K -n iam get secret openfga-secrets -o go-template='{{range $k, $v := .data}}{{$k}}{{"\n"}}{{end}}'
   # must list OPENFGA_DB_PASSWORD and OPENFGA_PRESHARED_KEY
   K -n pydanticos exec deploy/api -- sh -c 'test -n "$EAP_OPENFGA_PRESHARED_KEY" && echo "key present"'
   ```

   OpenFGA is deployed with preshared-key authentication (`OPENFGA_AUTHN_METHOD=preshared`,
   `deploy/k8s/iam/openfga.yaml`). If either command shows no key: add the field `OPENFGA_PRESHARED_KEY` to the deploy
   secret item (16 or more of `A-Za-z0-9._~-`, for example `openssl rand -hex 32`, straight into the secret manager),
   deploy, and check again. An installation that runs OpenFGA without authentication (not this manifest) enables it by
   setting that field and `OPENFGA_AUTHN_METHOD=preshared` on the server; the API and the worker need no other change
   (the key is optional for them, and sent only when present).
2. Sign-in through ZITADEL works, your account is a member with the role `admin`, and every person who needs access is a
   member with a role (Studio, Settings, Members).
3. A fresh backup of the databases exists (the nightly `postgres-backup` job, or run it now).

### 1. Bootstrap the store and the model

```sh
K -n pydanticos exec deploy/api -- python -m eap_iam_openfga.bootstrap --dry-run   # reads and plans, writes nothing
K -n pydanticos exec deploy/api -- python -m eap_iam_openfga.bootstrap             # prints the two ids
```

It finds or creates the store `durable` and writes the model only when it changed. It prints `EAP_OPENFGA_STORE_ID` and
`EAP_OPENFGA_MODEL_ID`; neither is a secret. Run it again after any release that changes
`plugins/iam-openfga/model/durable.fga`, and update the model id (a pinned id keeps the old model).

### 2. Put the ids in the ConfigMap and deploy

In `deploy/k8s/configmap.yaml` set `EAP_OPENFGA_STORE_ID` and `EAP_OPENFGA_MODEL_ID` to the printed values (leave
`EAP_IAM_POLICY: openaccess`), merge, deploy, and check:

```sh
K -n pydanticos exec deploy/api -- printenv EAP_OPENFGA_STORE_ID EAP_OPENFGA_MODEL_ID EAP_IAM_POLICY
# After an incompatible release the current StatefulSet is worker-<sha> (deploy/scripts/workers.sh status).
K -n pydanticos exec statefulset/worker -- printenv EAP_OPENFGA_STORE_ID EAP_IAM_POLICY
```

### 3. Backfill: dry run, review

```sh
K -n pydanticos exec deploy/api -- python -m eap_iam_openfga.backfill --tenant studio --owner-email <your e-mail>
```

Review the counts: `link:<kind>` must equal the number of agents, workflows, knowledge bases, secrets, schedules, MCP
servers and API keys; `owner:<kind>` covers your two subjects (and recorded creators). "rows skipped" must be 0.

### 4. Backfill: apply, and check

```sh
K -n pydanticos exec deploy/api -- python -m eap_iam_openfga.backfill --tenant studio --owner-email <your e-mail> --apply
K -n pydanticos exec deploy/api -- python -m eap_iam_openfga.reconcile --tenant studio     # dry run: 0 to add
```

### 5. Switch the policy

Make sure test users exist: one `editor` and one `viewer` besides your `admin` account. Then set
`EAP_IAM_POLICY: openfga` in `deploy/k8s/configmap.yaml`, merge and deploy.

### 6. Link what was created in between, and smoke test

A resource created between step 4 and the switch has no link yet (nobody, not even an admin, can act on it). The worker
adds the links when it starts under `openfga`; the backfill adds the owners too:

```sh
K -n pydanticos exec deploy/api -- python -m eap_iam_openfga.backfill --tenant studio --owner-email <your e-mail> --apply
```

Sign in to Studio as each test user (a private window each):

| Check | admin | editor | viewer |
|---|---|---|---|
| Agents, workflows, knowledge bases are listed and open | yes | yes | yes |
| Run an agent (Playground) or a harmless workflow (not the Architect) | works | works | refused, with the reason |
| Edit and save a draft | works | works | refused |
| Create a secret or an MCP server | works | refused | refused |
| Access tab of an agent (and a role or member grant on one test workflow) | can add and remove; the grant takes effect | read only | read only |
| Ask the Architect to list agents | works | works | works (read tools only) |
| Ask the Architect to create an agent | drafts it | drafts it | explains it is read-only; nothing is saved, no approval card |
| Settings, Members | shown | hidden | hidden |

Also check: an API key client still works (same scopes), a scheduled workflow runs, and the API log has no
`policy engine unavailable`. If any check fails, roll back.

### 7. Verify

`GET /api/v1/iam/capabilities` answers `"policy": {"name": "openfga", ...}`; Studio shows the Access tab.

### 8. Agent-bound grants: dry run, then apply

```sh
K -n pydanticos exec deploy/api -- python /app/scripts/iam/backfill_agent_grants.py --tenant studio --json /tmp/grants.json
K -n pydanticos exec deploy/api -- cat /tmp/grants.json > grants.json     # review; names only
K -n pydanticos exec deploy/api -- python /app/scripts/iam/backfill_agent_grants.py --tenant studio --apply --operator <you>
```

The news workflows (`http.request` with `secret:` references) and the agents of their agent steps must be in the report.
Exit code 1 after `--apply` means a grant is missing: do not continue. Details: "Agent and workflow grants" below.

### 9. Enforce the grants

Enforcement is on by default once the policy is `openfga` (the API and the worker both read `EAP_AGENT_GRANTS_ENFORCE`;
unset follows the policy). Keep `EAP_AGENT_GRANTS_ENFORCE: "1"` explicit in `deploy/k8s/configmap.yaml`, merge, deploy.
Then verify the news workflows still post: look at the next scheduled run of each (start one by hand only if an extra post
is acceptable). It must succeed with no `permission_denied` event; if one appears, grant what it names in the workflow's
or agent's Access section, or set the switch to `"0"` and deploy (a deliberate opt-out: see "Turning it on").

### Rollback

Set `EAP_IAM_POLICY: openaccess` and `EAP_AGENT_GRANTS_ENFORCE: "0"` in `deploy/k8s/configmap.yaml`, merge, deploy. Every
signed-in person is admin again and nothing is gated, as before the switch. No data is changed back and no migration is
undone. What stays in OpenFGA (the store, the model, links, owners, grants) is harmless: `openaccess` never reads it.

Before switching on again, repeat from step 3, because nothing was registered or unregistered meanwhile (the worker's
link reconcile adds missing links at its start, but never removes a tuple): run
`python -m eap_iam_openfga.reconcile --tenant studio --apply --prune` (dry run first without the two flags) to link new
resources and drop the tuples of deleted ones, and check the Access tab of any secret or MCP server that was deleted and
created again under the same name while rolled back: it would still carry the old grants.

## Agent and workflow grants

An admin authorises an **agent or a workflow** to use an **MCP server**, a **named secret** or a **connection**
([Connections](connections.md)), and an **agent** to read, or
read and write, a **shared memory store** ([Shared memory stores](memory/shared-memory.md)). Those are the only grants: runs of
that agent may use what it was granted, whoever started the run, and nobody's personal credential is used implicitly. The
tenant-wide rule "every member may name any `secret:<name>`, every agent may call any registered server" goes away once the
grants are on. The design is an internal design note.

| Grant | Object | Meaning |
|---|---|---|
| use an MCP server | `mcp_server:<t>/<server id>` | runs may call the server's tools (an agent's calls and a workflow's `mcp_tool` steps), and the server's own bound credentials (sealed headers and env values, `secret:<name>` in a managed server's env) come with it |
| use a secret | `secret:<t>/<name>` | runs may resolve `secret:<name>` in `http.request`, a built-in tool argument or an MCP tool argument |
| use a connection | `connection:<t>/<connection id>` | runs may call through the connection; the secrets it names come with the grant, as a server's credentials do |
| read a memory store | `memory_store:<t>/<id>` (`reader_agent`) | the agent's runs may recall from the store (`can_read_as_agent`) |
| read and write a memory store | `memory_store:<t>/<id>` (`writer_agent`) | also save and forget records (`can_write_as_agent`) |

Memory store grants are for agents only. Unlike the other two, they are not part of a run's start-time set: the worker asks
the engine before every call, so a revoke reaches a run in flight, and a child agent run needs the grant of every parent
agent too.

A connection has no owner, no per-person access and no registration in the policy engine: who may grant or revoke one is the
tenant's `manage_connections` (admin), checked by the platform, not `can_grant_use` on the object. An agent lists the
connections it may use in its spec (`connections`, at most 32 names); a workflow names one literally in the `connection`
input of an `http.request` step, so publishing knows every connection a version uses. A name computed at run time grants
nothing.

The grant is an OpenFGA tuple `agent:<t>/<id>` (or `workflow:<t>/<id>`) `granted_to` the resource; the model answers
`can_use_as_agent`. `can_grant_use` on a server or secret is **admin only** (editors and owners lose it; the old `usable_by`
relation is now `legacy_usable_by`, read by nothing). A server grant does not grant secrets a person names in arguments: a
`secret:<name>` reference needs its own grant. Grants follow the agent or workflow, all versions (a connection's by id,
so renaming it keeps them). Deleting a server, a secret, an
agent or a workflow removes its tuples. Needs a policy engine that keeps grants (`openfga`; the transitional `openaccess` has no
grants, so nothing below is written or enforced with it).

### Granting

- **Studio** shows an "Access" section on the agent page and on the workflow page: the granted servers, secrets and connections, who granted
  each and when, the credentials a server carries, and "granted, unused by the latest version" for a grant the newest version no
  longer needs. Admins can add and remove (for a connection: whoever has `manage_connections`); everyone who may read the
  agent or workflow sees the list.
- **API**: `GET /api/v1/agents/{id}/access`, `POST /api/v1/agents/{id}/grants` (body `{kind: mcp_server | secret | connection | memory_store, name, access?}`; `access`, `read` or
  `write`, is for a memory store),
  `DELETE /api/v1/agents/{id}/grants?kind=&name=`, and the same under `/workflows/{id}`. Writes are admin only (403 for an editor,
  404 for a non-member, 503 `grants_unavailable` when the engine keeps no grants). Every grant and revoke writes an audit row
  (`grant_agent_use`, `revoke_agent_use`; resource the agent or workflow, `detail.name` = `<kind>:<name>`, `detail.reason`).
- **Publish is the grant.** When a new version of an agent or workflow (a publish, a restore, the Architect's publish card, the
  control tool `agent.publish`) newly uses an MCP server, a literal `secret:` reference, (an agent) a name in its `secrets`
  list, a connection or a memory store in a mode that is not granted yet, the publish
  card says "This version newly uses MCP server `x`, secret `y`. Approving grants them." (`GET .../publish-grants` returns the line
  and whether the caller may approve). **An admin's approval writes the grants** (audit reason `published version N`, or `approved
  publish` for a card); a person who is not an admin cannot approve such a publish (403 `grant_approval_required`). A version that
  uses nothing new publishes as before. A version that drops a server leaves the grant in place; revoking is never automatic.
  Unregistered names (no such server, secret or connection), secrets reserved for an OAuth client and references computed at run time
  are not granted. An agent's instructions never grant: an agent that is told to pass a stored secret to a tool declares the
  name in [`secrets`](secrets.md#declaring-the-secrets-an-agent-uses).

### At run time

When a run starts the worker asks the policy engine once what its subject may use (the agent; for a workflow run the workflow),
stores the answer on the run (`runs.grant_set`, migration 0040) and every gate reads that stored set:

| Gate | Refused when |
|---|---|
| an MCP tool call, and listing a server's tools (no connection is made, no credential is sent) | the server is not in the set |
| a `secret:<name>` a tool call would resolve (built-in or MCP tool, agent run, workflow step or tool run) | any such name is not in the set, checked before any value is read |

The set also holds the ids of the granted connections (`connections`, left out when there are none), for the calls made
through a connection. A set without the key, such as that of a run started before connections could be granted, allows no
connection. The worker asks the engine for connections in a call of its own: when only that call fails (an OpenFGA model
without the `connection` type), the run keeps its servers and secrets and is not marked `unavailable`. So add the new model
(`python -m eap_iam_openfga.bootstrap --model-file ...`, then set `EAP_OPENFGA_MODEL_ID` to the printed id) before
granting connections.

The refusal is the tool's result, with the code `permission_denied` and the message
`agent X is not authorized to use MCP server Y` (or `secret Y`, `workflow X ...`), as for every other caller
([How a tool call is guarded](tools/guarded-tool-calls.md)). It also writes a `permission_denied` run event
(`not_granted` or `authz_unavailable`) and never fails the run by itself.
Names are checked before values are read, so a refusal says nothing about whether a secret exists. A call that
names an ungranted secret asks no approval: no grant, no approval card. A workflow's `http` and `tool` steps use the workflow's
grants; its agent steps are agent runs and use the agent's own grants (wrapping an unauthorized agent in an authorized workflow
does not authorize it). A child run (an agent used as a tool) takes the intersection with its parent agent run's set. A revoke
reaches the next run; a run in flight keeps its start-time set. When the engine cannot answer at start, the run gets an empty set
marked `unavailable` and nothing gated is allowed (the run itself still runs); the next run asks again. Limitations of this first
version: an API key's scopes are not intersected into the set; the refusal event names the resource (never a value) whoever reads
the run.

### Runs without a grant set

While grants are enforced, only a stored set allows anything gated. A run that has none (a direct tool run, any other run
kind, an agent or workflow run that started before enforcement was switched on) is refused every `secret:` reference, every
connection and every MCP server with `permission_denied` (`run <id> is not authorized to use secret Y`).

- **Direct tool runs** (`POST /api/v1/tools/{tool_id}/runs`): when the input of `http.request` names secrets, the API asks
  at start which of them the caller holds `grant_use` on (admins) and stores exactly those on the run. The others are
  refused when the tool runs. A retry with the same `run_id` that would start a run holding a secret the retrying caller
  may not grant answers 409. The API decides as the worker does (the same function): with enforcement off in the API no
  set is stored and a worker that enforces refuses every reference.
- **Switching enforcement on** while agent or workflow runs are in flight refuses their later gated calls, and a run
  waiting for approval of such a call may fail on resume: let runs finish first (a deploy drains them). Selecting `openfga`
  with the switch unset does this implicitly. A run without a stored set is never silently let through: it gets an empty set,
  so its gated calls fail with `permission_denied` and a `permission_denied` event, visible on the run.

### Sub-workflows

A [`workflow` step](workflows/sub-workflows.md) runs another workflow of the same tenant.

- **Publish** (and restore, the Architect's publish card and the control tool `workflow.publish`) of the parent needs
  `run` on every workflow the spec calls: a role that gives it, or a `runner` grant on that workflow. An unreadable
  child answers 404, a readable one the caller may not run 403. Drafts are not checked.
- **Run time.** The child run acts as `run:<parent>` for the person (and roles) the parent acts for. Its start-time set
  is what the **child workflow** is granted **intersected with the parent run's set**, at every level, so calling a
  workflow never gives the parent's runs more than the parent has, nor the child more than it has on its own. An
  `unavailable` parent set stays unavailable below. A child's agent steps are agent runs and use their agents' grants.
- **Publish is the grant** for the children too: the parent's publish card lists the MCP servers, secrets and connections the
  called workflows (and theirs) use that the parent is not yet granted. A child that starts using something new in a
  later version is refused in the parent's runs (`permission_denied`) until the parent is granted it.
- Run access (reading, approving, cancelling a child run) is that of the child workflow.

An agent's [workflow tools](agents/workflow-tools.md) follow the same rules with the agent as the parent: publishing it
(also a restore, a publish approval and a draft test run) needs `run` on each workflow, its publish card lists what those
workflows use and grants it to the agent, and the child run's set is the workflow's grants intersected with the calling
agent run's.

### Turning it on (operator steps)

Enforcement follows the policy engine unless you say otherwise. `EAP_AGENT_GRANTS_ENFORCE` unset means **on** under every
policy but `openaccess` (so under `openfga`: the grants are enforced the moment the policy is selected, and a deployment that
forgot the switch is not open to direct tool runs and runs without a grant set using any tenant secret), and **off** under
`openaccess` (or no policy). An explicit `1` or `0` always wins. `0` under `openfga` is an opt-out: the API and the worker
start, and in `EAP_AUTH_MODE=production` each logs a warning at start that names the setting and the risk (it is not
refused: this repository has no acknowledgement setting for it, and the opt-out is how the backfill steps below are
staged). The gates still need the engine to keep grants, so both must be true: the engine keeps grants **and** enforcement
is not switched off. While `EAP_IAM_POLICY=openaccess` the grant API answers 503, publishes are
unchanged and no run stores or checks a set; `EAP_IAM_POLICY` is not changed by any of this. The steps for a tenant (for example
`studio`), after the switch to `openfga` ("Switching to OpenFGA" above, whose steps 8 and 9 are these in short; the
deployment already puts the `EAP_OPENFGA_*` settings on the API **and the worker** and holds `EAP_AGENT_GRANTS_ENFORCE`
in the ConfigMap):

1. **Migrate**: `uv run alembic -c packages/db/alembic.ini upgrade head` (0040 adds `runs.grant_set`). The worker image needs the
   same IAM plug-in distribution as the API (`eap-iam-openfga`) and the same `EAP_IAM_POLICY` / `EAP_OPENFGA_*`, because the worker
   asks the engine at run start.
2. **Report** (dry run, writes nothing; works with any engine):
   `EAP_DATABASE_URL=... uv run python scripts/iam/backfill_agent_grants.py --tenant studio --json report.json`.
   It lists, per agent and per workflow, the MCP servers and secrets its **published versions** (all of them: a pinned schedule may
   run an old one) would be granted, the latest draft's extra uses marked `draft` (never granted), dangling names (not registered:
   reported, not granted), definitions with run-time (`dynamic`) references (only the static part is granted), agents and workflows
   with nothing to grant, and servers and secrets no spec names. **The news workflows (`http.request` with `secret:` refs) and the
   agents of their agent steps must be in it.** Read it once.
3. **Apply**: `... backfill_agent_grants.py --tenant studio --apply --operator <you>` writes the grants (audit actor
   `backfill:<you>`), re-reads them and diffs (exit 1 when one is missing); running it twice writes nothing the second time. This
   needs `EAP_IAM_POLICY=openfga` for the process. Archived definitions are skipped.
4. **Enable**: with `openfga` selected this is the default; set `EAP_AGENT_GRANTS_ENFORCE=1` to make it explicit (or leave it
   unset) on the **worker** (the gates) and the **API** (Studio says the grants are enforced; direct tool runs get their
   starter's set), with no run in flight, and restart both. Stage the switch to `openfga` with `EAP_AGENT_GRANTS_ENFORCE=0` until
   the backfill is applied, then unset it. Runs that start after the
   restart use their start-time sets.
5. **Verify**: run one news workflow; its run's `grant_set` (and a `permission_denied` event, if anything is missing) says what it
   may use. To revert: set `EAP_AGENT_GRANTS_ENFORCE=0` and restart the API and the worker (nothing is lost; the grants stay).

The old `legacy_usable_by` tuples are inert after the model change; delete them with the OpenFGA CLI when convenient. Grants are
tuples, so they live in OpenFGA's database (backed up with it).

## API keys in the policy path

An OAuth connection to the MCP endpoint is a tenant key underneath (scopes `mcp` and `architect`, `oauth_grant_id` set)
that the `oauthgrant` identity plugin (`plugins/iam-oauthgrant`) resolves from an `eat_` access token. The plugin is put at the
head of the identity chain only while `EAP_MCP_OAUTH_ENABLED` is on and answers for the MCP endpoint alone. The key's
scopes, narrowed by `EAP_MCP_OAUTH_MAX_SCOPES`, are all the token may do; with a membership source, the token also stops
working (401) once the person who approved is no longer an editor or an admin.

An API key is decided like every caller, in the policy engine (`openfga`), after its allowlists and the scope the route
needs (`eap_iam.permits`). The rules are data in core (`eap_iam.keys`), so every engine shares them.

**A tenant key** (owner none) does exactly the actions its scopes list, and everything else is denied
(`deny:key_scope`). No role is involved, its creator's included.

| Scope | Actions |
|---|---|
| `mcp` | `read` on the tenant, agents, workflows, schedules, knowledge bases, memory stores, MCP servers and runs |
| `agui:run` | `read` and `run` on agents and workflows; attachment upload (tenant `write`) |
| `manage` | the `mcp` reads; `create` and `edit` agents, workflows, knowledge bases and schedules; `run` them; tenant `run` and `write` |
| `publish` | `publish` (restore included) and `archive` agents and workflows |
| `approvals:own` | `approve`, for runs the same key started only ([Approvals](#approvals)) |
| `architect` | `read` on the tenant, agents, workflows and runs; `create`, `edit`, `approve`, `publish` and `archive` agents and workflows; `run` them; `create` and `edit` schedules (not delete). Only an MCP OAuth connection's backing key carries it, beside `mcp` and so with its reads ([MCP OAuth](mcp-control.md#connect-an-oauth-client-chatgpt)); no key route mints it. `approve` holds for the Architect runs (and their sub-agent runs) the same connection started only, not for workflow runs. These are the rights the connection's cards use: the endpoint offers it the read tools and, to change anything, only `agent.chat` and `approvals.decide`; its Architect may also [start a published workflow, and create or change a schedule, after approval](mcp-control.md#connect-an-oauth-client-chatgpt) |
| `otlp` | OTLP ingest |
| `run` | `run.external` on the key's workflows ([External access](#external-access-run-keys)) |

A key's allowlists (`agent_ids`, `workflow_ids`, `memory_store_ids`) narrow this: a resource not listed looks unknown,
and setting any of the three limits all three, the ones left out to nothing. No scope writes a memory store
([external read access](memory/shared-memory.md#external-read-access)).

So no tenant key can grant a server or a secret to an agent, create secrets, MCP servers or API keys, manage
connections, members or settings, read the audit log or tenant-wide telemetry; and `manage` alone does not publish or
archive. `publish` and `approvals:own` are never defaults and nothing implies them. To publish over MCP a key needs
`manage` (the tool changes things) and `publish`.

**A personal key** is its owner, with the owner's **current** roles and grants, narrowed by its scopes: `manage` covers
whatever the owner may do, `mcp` every read, `agui:run`, `publish` and `otlp` the actions above, each only as far as the
owner may. Deciding an approval always needs `approvals:own`. An editor's key therefore has no admin-only action,
whatever its scopes.

**A run a key started** (its AG-UI or API turn, the runs those start, a run subscription the key made) records the key
(`runs.started_by_key`; children copy it) and acts with that key's rights as they are now, never with the rights of
whoever created the key: the Architect's control calls and the
[workflow management tools](#agents-that-manage-workflows) are evaluated as the key (same scopes and allowlists; to
change anything through either the key needs `manage`), a revoked or expired key leaves them no access, and the
Architect is [read-only](#viewers-and-the-architect) unless the key may create agents.

**`openaccess`** asks no per-resource question: every principal the constraints let through is allowed, keys included.
The approval rule below holds under every engine.

## Approvals

Every decision (a gated tool call, a workflow approval or input step), from REST, the MCP tool `approvals.decide` or an
AG-UI `resume[]`, goes through one service (`eap_api/services/approvals.py`; a test refuses any other caller), which
checks, before anything is written:

1. **A person decides.** An API key decides only with the `approvals:own` scope, and only for a run that same key
   started (itself or through a run it started). A run never decides. Anything else is 403 `approval_needs_person`.
2. **`approve`** on the workflow or agent the run belongs to.
3. **For an approval of a gated call that changes a definition**, that right on the target: `publish` for publish and
   restore cards, `archive` for archive cards, `run` on the workflow for a schedule or `run_now` card (a target that
   cannot be told takes an admin). The cards of the Architect, the control tools and the
   [workflow management tools](#agents-that-manage-workflows) are all covered. A publish also needs `run` on every workflow the definition runs, and an admin when it newly uses a
   server or a secret (403 `grant_approval_required`); the admin's approval writes the grant. A publish that takes the
   workflow's draft agents with it (`publish_agents`) needs all of this for each of those agents too. A denial needs
   only 1 and 2. Approving a call that connects or installs an MCP server also needs an interactive person, as a tier 3
   card does ([MCP servers](architect.md#mcp-servers)).
4. **For an approval of an [operation card](#agents-that-propose-operations-as-cards)**, the rules of that card, in this
   order, after 1 and 2: a **tier 3** card is approved only by an interactive person (`eap_iam.interactive_person`: a
   `user` whose sign-in declares `interactive`, see [What a plug-in declares](#what-a-plug-in-declares)) who is the person
   the run acts for, within the hour the card lives (403 `tier3_needs_person` for a key, a grant token, a run, a service, a
   webhook or another person; a positive check, so a kind of caller added later is refused until its plug-in says it is a
   person; it runs before every rule below); the approver sends the `card_hash` of the card they were shown (409
   `card_required` without it or with another, nothing written); a card that asks for input is approved over REST only (409
   `approve_in_studio` for `approvals.decide` and AG-UI); an operation marked `self_only` is approved by the person the run acts for (403
   `self_only_needs_the_person`); the approver has the operation's own right on its target, and, for a card that
   grants access, the right to approve that (an admin; 403, nothing written, audited); and what the card depends on is
   what it was when the card was written (409 `changed_since_card`: the proposal is closed `stale` and the run is told
   why). The change is then made once, in the approver's own request and with the approver's rights, and the run is
   woken after it with a minimal result (`operation.<id>` audit row). The inputs the approver typed on the card are
   checked against the card's fields before anything is claimed (422 `input_required`, `input_unknown`, `input_invalid`,
   naming the field and never the value), reach the one service that needs them in the approver's own request, and are
   never stored, logged or answered. A key with `approvals:own` or `architect` approves a card of tier 1 or 2 of a run it
   started (`architect` alone: an Architect or sub-agent run, not a workflow's) with the same rules, with its own rights.

Each recorded decision writes an `approval_decision` audit row in the same transaction as the decision event, and a
refused one a `denied` row: who (a personal key's owner, with `via_api_key`), the run, the approval and the decision,
never the comment or submitted data. A comment is at most 2000 characters through every entry point.

Every surface shows an operation card the same way: the inbox item (REST `GET /approvals`, MCP `approvals.list`) has `card`,
`card_hash` and a `summary` that says all of it, `card.grants.can_approve` and `card.grants.message` are added for the
viewer (they are no part of what the hash covers), and approving sends the hash (`card_hash` in the REST body and the
`approvals.decide` tool, `payload.card_hash` in an AG-UI `resume[]` entry; the interrupt's `message` is the `summary` and
`metadata.pydanticos.card_hash` the hash). A client that knows no cards shows the `summary` and cannot approve.

An AG-UI `resume[]` entry whose approval is already decided (or whose run has ended) decides nothing and needs none of
the above. All open entries of a resume are checked before the first is recorded.

## Personal API keys

A signed-in person can make API keys of their own (Studio's Profile page, `POST /api/v1/iam/me/api-keys`); tenant keys
(created by admins, owner none) are unchanged.

- **Ownership.** `api_keys.owner_subject` (for example `zitadel:<sub>`) and `owner_email` (the e-mail at creation, for
  display) name the person; both are NULL on a tenant key and on every key that existed before migration 0039.
- **Routes** (people only: a sign-in whose plug-in declares `personal_api_keys`, see
  [What a plug-in declares](#what-a-plug-in-declares); a call made with an API key or the loopback dev bearer is 403
  `not_a_person` with a message saying so): `POST /api/v1/iam/me/api-keys` (name, scopes, optional `expires_at`; 201 with
  the `key` once, `Cache-Control: no-store`), `GET` (own keys: prefix, scopes, status, created, last used, expiry; never
  the secret), `DELETE /{id}` (revoke, idempotent; another person's key, a tenant key and an unknown id are one 404).
  At most 20 active personal keys per person, still inside the tenant's 100.
- **Scope cap.** A key may carry only scopes the owner's roles allow (`eap_iam.ROLE_SCOPES`): viewer `mcp` (read);
  editor `agui:run`, `mcp`, `manage`, `publish`, `approvals:own`; admin also `otlp`. A person who is not a member of the tenant gets 403. With no
  membership source configured nothing records a person's roles; the owner counts as admin, as every user does under the
  transitional `openaccess` engine, and the stored scopes stand at use time.
- **Expiry.** Always set: default 90 days, at most 365 days from now.
- **Using a key.** The `apikey` plug-in resolves it as a key principal (`kind="api_key"`, `subject` the key id, so
  conversations and the key-active check behave as before) with `on_behalf_of` the owner and `extra["owner"]`. Its scopes
  are the key's scopes intersected with `scopes_for_roles(owner's CURRENT roles)`, and its roles are those roles. The roles
  come from the membership source (the factory context carries it, so the plug-in imports no other plug-in) and are cached
  for 60 seconds per owner: **a removed member's keys stop working, and a demoted member's scopes shrink, within 60
  seconds**; a membership source that fails answers 503 (fail closed). Revoking a key is immediate.
- **Attribution.** Audit rows and runs started with a personal key name the owner as the actor (`actor_kind` `user`,
  `actor_subject` the owner); audit `detail.via_api_key` carries the key id, the non-secret part of the prefix.
- **Admins** still list and revoke every key of the tenant in the API keys section; the listing now has `owner_subject`
  and `owner_email`.
- **The secret** is shown once, stored only as a salted hash, never logged, and absent from every error text.

## Inbound webhook signatures (`webhook`)

`POST /api/v1/hooks/{trigger_id}` takes no sign-in (see `docs/webhooks.md`). It accepts the
principal kind `webhook` and no other, so the chain consults only the `webhook` provider there: a dev bearer, an Access
JWT or an API key is never read. The provider verifies the trigger's HMAC over the raw body (`RequestView.body`, set only
by this route together with `route_params`) and answers a `webhook` principal whose subject is the trigger id and whose
grant is the trigger row (start a run of exactly its workflow). Every other route lists the kinds it accepts and none
lists `webhook`, so a signature authenticates nothing else. The plug-in is added to the chain whenever it is installed,
whatever `EAP_IAM_IDENTITY` lists. A run it starts records `principal = webhook:<trigger id>`,
`started_by_kind = webhook` and acts on behalf of nobody (`on_behalf_of` empty, no roles): a person's approval of a
trigger never makes its runs that person.

The hook route asks no policy engine: the authority is the approved trigger row, which also selects the tenant. Managing
triggers is decided like every resource (`services/webhook_triggers.py` takes an `Access`): `read` on the workflow to see
a trigger and its deliveries, `edit` to change it, and `grant_use` on its secrets (admin) to enable it or to add a secret
to an enabled one; generating a signing secret is `create` secret. Agent-bound grants apply to a webhook run as to any
run (the workflow's grants for its steps, each agent's for agent steps). Details: `docs/webhooks.md`, "Who may do what"
and "The identity of a webhook run".

## External access (`run` keys)

An external agent authenticates with a tenant API key whose only scope is `run`: it belongs to an external client, has a
non-empty workflow allowlist, allows no agent and expires. The action `run.external` needs that scope
(`eap_iam.constraints.ACTION_SCOPES`), so such a key is refused by every other route and every other key is refused by
`run.external`; no role lets a person hold a personal `run` key. Such a key is asked about through
`services/authz.py`; `openfga` allows it exactly that action ([the key rules](#api-keys-in-the-policy-path)). Managing external clients, keys and exports is
`tenant.manage_external_access` (admin); reading them is `tenant.read_external_access` (editor). See
`docs/external-access.md`. The external routes are the MCP run surface (`/api/v1/external/mcp`) and the A2A server
(`/api/v1/external/a2a/{endpoint_id}`); both take a `run` key only, apart from the A2A public Agent Card, which anyone
may read and which lists no workflow. A key of another tenant than the endpoint's reads it as not found.

## The actor and the audit log

`created_by`, `published_by` and `decided_by` carry the principal's subject (the e-mail of an Access user); a run records
`principal`, `on_behalf_of` and `started_by_kind` (NULL on runs from before: legacy). Every mutating API call and every
mutating MCP control tool call writes one `audit_log` row (actor, action, resource, outcome, request id; never a body or
a credential). `GET /api/v1/audit` lists them (filters `actor`, `action`, `resource_kind`, `resource_id`, `outcome`,
`since`, `until`; cursor). `EAP_AUDIT_RETENTION_DAYS` (default 400, `off` keeps all) bounds the table; the worker prunes
daily. The implied-permissions report is `GET /api/v1/iam/implied-permissions`: read only, nothing is enforced.

## Roles and your own profile

ZITADEL projects carry three roles: `admin` (manages the tenant: members, secrets, API keys, the audit log, and
everything an editor does), `editor` (builds and runs agents, workflows and knowledge bases) and `viewer` (read-only).
They are recorded but not enforced until a policy engine replaces `openaccess`. Studio's account menu (sidebar footer)
and Settings, Profile show the caller's identity, roles, sign-in method and, for ZITADEL, the session expiry and links to
the issuer's self-service console (`<issuer>/ui/console/users/me`: password, second factor, passkeys). Profile's recent
activity reads `GET /api/v1/audit?actor=me`: the caller's own rows, open to every signed-in person (not only an admin),
still tenant-scoped, and not itself recorded as `audit.read`.

## `GET /api/v1/iam/capabilities`

The active plug-ins, the policy engine's features, the caller (`me`) and the `kind.action` strings the caller may do.
Names and flags only; people routes only (a key gets 401).
