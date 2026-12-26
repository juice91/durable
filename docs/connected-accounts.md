# Connected accounts: setting up

Each person connects their own account at an app (Gmail, Google Calendar, Google Drive), and the platform keeps the
access sealed. What is built today is the connection itself: connect, reconnect, check and disconnect. **Agents cannot
use a connected account yet**; that is the next phase of the [design](design/connected-accounts.md).

**Studio does not show these settings for now.** Until agents can use a connected account, Studio leaves out the
**Settings → Apps** and **Settings → Connected accounts** tabs, and a link to either opens Appearance. The API and the
stored apps, clients and connections stay as described below; the steps that name those tabs apply when they return.

Nothing can be connected until an admin has done all of this.

## 1. Settings

| Variable | Value |
|---|---|
| `EAP_SECRETS_KEY` | the platform key; account credentials are sealed under it |
| `EAP_EXTERNAL_BASE_URL` | the public https origin of the API |
| `EAP_ACCOUNT_RETURN_URLS` | the pages a sign-in may end on, for Studio `studio=https://<studio host>/settings?tab=connected-accounts` |

`<EAP_EXTERNAL_BASE_URL>/api/v1/oauth/callback` takes no platform credential (a single-use state names the connect
attempt) and must be reachable by the person's browser. Behind a sign-in gate, let the browser through to that path
([exposure](expose.md)).

## 2. The provider's OAuth client

At the provider (Google Cloud console): create a **web application** OAuth client, register the redirect URI Studio
shows under **Settings → Apps**, and add the scopes of the apps you will offer. What the console says about user limits,
verification and the "unverified app" warning applies to you; see
[the facts to verify](design/connected-accounts.md#13-operator-facts-to-verify-before-the-first-connect).

In **Settings → Apps** enter the client ID, put the client secret into a stored secret through the masked input, and
save. That secret is reserved from then on: no agent, workflow, header, tool argument or connection may use it, and it
cannot be deleted while the client names it. Rotate it by storing the new value under the same name. A different client
ID disconnects everybody, after asking.

## 3. Apps and people

Add apps from the directory on the same page. Each person then connects under **Settings → Connected accounts**.

- Only a person's own sign-in can connect (an API key cannot, and the development bearer only in development).
- Admins see which apps a member connected, their status and dates, through
  `GET /api/v1/iam/members/{member}/connections`, and can end them with `DELETE`. They never see the account.
- Disconnecting asks the provider to end the access and deletes the credential. If the provider cannot be told, it is
  tried again for a day.
- Removing a member disconnects their accounts at once. A member removed in the identity provider's own console is
  disconnected a day after the platform's hourly check first finds them gone. The check covers the people of the
  configured membership source only; end anybody else's connections yourself.
- Turning an app off refuses new sign-ins and keeps connections. Removing it ends them.

## Key rotation

After adding a new `EAP_SECRETS_KEY` and moving the old one to `EAP_SECRETS_OLD_KEYS`, re-encrypt the accounts before
you drop the old key:

```sh
EAP_DATABASE_URL=... EAP_SECRETS_KEY=... EAP_SECRETS_OLD_KEYS=... uv run python -m eap_run_store.reseal_accounts
```

It prints counts only, can be run again, and exits 1 when a value opens under none of the keys. It covers connected
accounts; other stored secrets keep their key id and still need the old key.

## Audit

`oauth_client.put`, `integration_app.create` / `update` / `delete`, `connected_account.connect` / `disconnect` /
`needs_reauth` / `revocation_abandoned`. Rows name the app, provider, account row id and capabilities, never a token,
code or account address.
