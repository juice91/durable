# eap-connected-accounts

Each person connects their own account at a provider (design: [connected accounts](../../docs/design/connected-accounts.md)).

| Module | What it is |
|---|---|
| `definitions` | The shipped provider definitions (Google), their capabilities and the vetted app directory |
| `oauth` | The authorization-code client with PKCE: authorize URL, exchange, refresh, revoke, userinfo |
| `broker` | Access tokens at use time (memory only, one refresh at a time per account) and disconnect with revocation |
| `store` | The storage protocol the broker works over; `eap_run_store.connected_accounts` implements it |
| `testing` | A fake provider and an in-memory store, for tests |

No web framework, database, DBOS or agent code (import-linter). Nothing here logs a token, a code, an account address
or a response body.

```sh
uv run pytest -q -p no:eap_db packages/connected-accounts
```
